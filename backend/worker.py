"""
Playwright CDP worker for Code_Sender_DLC.

Sole job: given an RNA number and request type (HAPPINESS or CANCEL),
navigate to the ticket in GSFS and trigger the appropriate send-code button.
Connects to a *second* Chrome on CDP port 9223.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

from backend.config import settings

logger = logging.getLogger(__name__)


def _now_hms() -> str:
    return datetime.now().strftime("%H:%M:%S")


class GSFSBlockedError(RuntimeError):
    """Raised when GSFS blocks the code send (e.g. already sent, button disabled)."""


@dataclass
class WorkerState:
    browser_connected: bool = False
    gsfs_tab_found: bool = False
    logged_in: bool = False
    current_screen: str = "DISCONNECTED"
    is_running: bool = False
    step: str = "idle"
    message: str = "Waiting for Chrome CDP..."
    last_error: Optional[str] = None
    in_flight_ncd: int = 0
    recent_logs: deque[dict] = field(default_factory=lambda: deque(maxlen=40))

    def to_dict(self) -> dict:
        return {
            "browser_connected": self.browser_connected,
            "gsfs_tab_found": self.gsfs_tab_found,
            "logged_in": self.logged_in,
            "current_screen": self.current_screen,
            "is_running": self.is_running,
            "step": self.step,
            "message": self.message,
            "last_error": self.last_error,
            "in_flight_ncd": self.in_flight_ncd,
            "recent_logs": list(self.recent_logs),
        }


class CodeSenderWorker:
    """Minimal Playwright CDP worker: navigate to RNA, click Send HP/Cancel Code."""

    def __init__(self) -> None:
        self.state = WorkerState()
        self._playwright: Any = None
        self._browser: Any = None
        self._page: Any = None
        self._attached_page_ids: set[int] = set()
        self._active_ncd_requests: set[int] = set()
        self._last_dialog_msg: Optional[str] = None
        self._last_rpc_ts: float = 0.0
        self._lock = asyncio.Lock()

    # ── Logging ──────────────────────────────────────────────────────────

    def _log(self, msg: str, level: str = "info", *, step: Optional[str] = None) -> None:
        if step is not None:
            self.state.step = step
        self.state.message = msg
        self.state.recent_logs.append({"time": _now_hms(), "level": level, "msg": msg})
        if level == "error":
            self.state.last_error = msg
            logger.error("[CodeSender] %s", msg)
        elif level == "warning":
            logger.warning("[CodeSender] %s", msg)
        else:
            logger.info("[CodeSender] %s", msg)

    # ── CDP Connection ────────────────────────────────────────────────────

    async def ensure_connected(self) -> bool:
        """Attach to Chrome on CDP port 9223 and locate the GSFS nxui tab."""
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            self._log("Playwright not installed. Run: pip install playwright", "error")
            return False

        if self._page is not None:
            try:
                if not self._page.is_closed() and "ngsfs-india.lge.com" in (self._page.url or ""):
                    self.state.browser_connected = True
                    self.state.gsfs_tab_found = True
                    return True
            except Exception:
                self._page = None

        try:
            if self._playwright is None:
                self._playwright = await async_playwright().start()
            if self._browser is None or not self._browser.is_connected():
                self._browser = await self._playwright.chromium.connect_over_cdp(
                    settings.CDP_URL, timeout=4000
                )
            self.state.browser_connected = True

            gsfs_page = None
            for ctx in self._browser.contexts:
                for p in ctx.pages:
                    if "ngsfs-india.lge.com/nxui" in (p.url or ""):
                        gsfs_page = p
                        break
                if gsfs_page:
                    break

            if not gsfs_page:
                self.state.gsfs_tab_found = False
                self.state.current_screen = "TAB_NOT_FOUND"
                self.state.message = "Chrome connected but GSFS (ngsfs-india.lge.com/nxui) tab not open."
                return False

            self._page = gsfs_page
            self.state.gsfs_tab_found = True
            self._attach_page_listeners(gsfs_page)
            await self.refresh_portal_state()
            return True

        except Exception as exc:
            self.state.browser_connected = False
            self.state.gsfs_tab_found = False
            self.state.current_screen = "DISCONNECTED"
            self.state.message = f"Start second Chrome via start.bat (CDP {settings.CDP_URL} offline: {exc})"
            return False

    def _attach_page_listeners(self, page: Any) -> None:
        pid = id(page)
        if pid in self._attached_page_ids:
            return
        self._attached_page_ids.add(pid)

        def _is_ncd(url: str) -> bool:
            return "/service/" in url or ".ncd" in url or ".do" in url

        def _on_request(req: Any) -> None:
            if _is_ncd(req.url or ""):
                self._active_ncd_requests.add(id(req))
                self.state.in_flight_ncd = len(self._active_ncd_requests)

        def _on_done(req: Any, failed: bool = False) -> None:
            if _is_ncd(req.url or ""):
                self._active_ncd_requests.discard(id(req))
                self.state.in_flight_ncd = len(self._active_ncd_requests)
                self._last_rpc_ts = asyncio.get_event_loop().time()

        async def _on_dialog(dialog: Any) -> None:
            msg = dialog.message
            self._last_dialog_msg = msg
            self._log(f"GSFS dialog: {msg}", "warning")
            if re.search(r"session\s*expired|log\s*in|timeout|otp", msg or "", re.IGNORECASE):
                self.state.logged_in = False
                self.state.current_screen = "OTP_REQUIRED"
            try:
                await dialog.accept()
            except Exception:
                pass

        page.on("request", _on_request)
        page.on("requestfinished", _on_done)
        page.on("requestfailed", lambda r: _on_done(r, failed=True))
        page.on("dialog", _on_dialog)

    # ── Core Helpers ──────────────────────────────────────────────────────

    async def _eval_json(self, js_fn: str, arg: Any = None) -> dict[str, Any]:
        """JSON round-trip to avoid Nexacro's window.Map overwrite crashing Playwright."""
        arg_json = json.dumps(arg)
        wrapper = (
            f"async (__argJson) => {{ "
            f"const __arg = JSON.parse(__argJson); "
            f"const __res = await ({js_fn})(__arg); "
            f"return JSON.stringify(__res ?? {{}}); "
            f"}}"
        )
        raw = await self._page.evaluate(wrapper, arg_json)
        if not raw:
            return {}
        return json.loads(raw) if isinstance(raw, str) else dict(raw)

    async def _safe_eval(self, js_fn: str, arg: Any = None) -> dict[str, Any]:
        try:
            return await self._eval_json(js_fn, arg)
        except Exception as exc:
            self._log(f"eval error: {exc}", "warning")
            return {}

    async def wait_for_ncd_idle(
        self, quiet_ms: int = 650, timeout_s: float = 25.0, min_wait_ms: int = 250
    ) -> bool:
        loop = asyncio.get_event_loop()
        start = loop.time()
        await asyncio.sleep(min_wait_ms / 1000.0)
        while (loop.time() - start) < timeout_s:
            in_flight = self.state.in_flight_ncd
            since_last = (loop.time() - self._last_rpc_ts) * 1000.0 if self._last_rpc_ts else 9999.0
            wait_cursor = await self._page.evaluate("""() => {
                try { if (window.application?.mainframe?.waitcursor?.visible) return true; } catch (e) {}
                return !!document.querySelector('.nexawaitcursor');
            }""")
            if in_flight == 0 and not wait_cursor and since_last >= quiet_ms:
                return True
            await asyncio.sleep(0.2)
        return False

    async def _dismiss_nexacro_alert(self, timeout_s: float = 4.0) -> str:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            res = await self._eval_json("""() => {
                const app = window.nexacro?.getApplication?.();
                const popups = app?.popupframes;
                if (popups && popups.length > 0) {
                    const pf = popups[popups.length - 1];
                    const form = pf.form || pf;
                    const msg = String(
                        form?.stMessage?.text || form?.staMessage?.text ||
                        form?.txtMessage?.text || form?.divMessage?.text ||
                        pf?._control_element?.handle?.innerText || ''
                    ).trim();
                    const okBtn = form?.btnOk || form?.btn_ok || form?.btnConfirm || form?.btnYes;
                    if (okBtn && typeof okBtn.click === 'function') {
                        okBtn.click();
                    } else if (typeof pf.close === 'function') {
                        pf.close();
                    }
                    return { found: true, msg };
                }
                const domBtns = Array.from(document.querySelectorAll(
                    'div[id*="Alert"] div[id*="btn"], div[id*="alert"] button, div[role="dialog"] button'
                ));
                for (const b of domBtns) {
                    const txt = (b.innerText || '').trim().toUpperCase();
                    if (txt === 'OK' || txt === 'YES' || txt === 'CONFIRM') {
                        const box = b.closest('div[id*="Alert"], div[id*="alert"], div[role="dialog"]');
                        const msg = (box?.innerText || '').trim();
                        b.click();
                        return { found: true, msg };
                    }
                }
                return { found: false, msg: '' };
            }""")
            if res.get("found"):
                return str(res.get("msg") or "")
            await asyncio.sleep(0.25)
        return ""

    # ── Portal State ──────────────────────────────────────────────────────

    async def refresh_portal_state(self) -> dict[str, Any]:
        if not self._page:
            return {"logged_in": False, "screen": "DISCONNECTED"}
        info = await self._safe_eval("""() => {
            const app = window.application;
            if (!app || !app.mainframe) {
                const crashed = document.readyState === 'complete' && (document.body?.innerText || '').trim().length === 0;
                return { logged_in: false, screen: crashed ? 'CRASHED' : 'LOADING', active_rna: null };
            }
            const mainV = app.mainframe.mainVframeset;
            const workV = mainV?.workVframeset;
            const loginEl = document.getElementById('MainFrame_mainVframeset_loginFrame');
            const loginH = loginEl ? Math.max(parseInt(loginEl.style.height || '0', 10) || 0, loginEl.getBoundingClientRect().height) : 0;
            const loginVisible = !!loginEl && loginH > 50 && loginEl.style.visibility !== 'hidden' && loginEl.style.display !== 'none';
            if (!loginEl || loginVisible || !workV) {
                return { logged_in: false, screen: loginVisible ? 'LOGIN' : 'LOADING', active_rna: null };
            }
            const mdi = workV.mdiFrameset;
            const frames = [];
            for (let i = 0; i < 20; i++) {
                const f = mdi?.['MENU' + String(i).padStart(5, '0')];
                if (f) frames.push({ key: 'MENU' + String(i).padStart(5, '0'), frame: f });
            }
            const classify = (f) => {
                if (!f) return 'OTHER';
                const url = String(f.formurl || f._formurl || f.form?.divMain?.url || '');
                const title = String(f.titletext || f._titletext || '');
                const fm = f.form?.divMain || f.form;
                if (/ServiceResultEntry|RW0101/i.test(url) || /Service Result Entry/i.test(title) || fm?.divWork?.divServiceReceiptInfo) return 'SERVICE_RESULT_ENTRY';
                if (/RepairHistory|CN0101/i.test(url) || /Repair History/i.test(title) || fm?.divLeft?.meServiceReceiptNo) return 'REPAIR_HISTORY';
                return 'OTHER';
            };
            let topKey = null; let topZ = -1;
            for (const item of frames) {
                const el = document.querySelector('[id$="_' + item.key + '"]');
                if (el && el.style.visibility !== 'hidden') {
                    const z = parseInt(el.style.zIndex || '0', 10);
                    if (z >= topZ) { topZ = z; topKey = item.key; }
                }
            }
            const topItem = frames.find(x => x.key === topKey);
            const screen = classify(topItem?.frame);
            const sreItem = frames.find(x => classify(x.frame) === 'SERVICE_RESULT_ENTRY');
            let sreLoadedRna = null; let sreHasInputs = false;
            if (sreItem) {
                const fm = sreItem.frame.form?.divMain || sreItem.frame.form;
                const rec = fm?.divWork?.divServiceReceiptInfo;
                if (rec) {
                    sreLoadedRna = rec.edtServiceReceiptNo?.value || rec.edtServiceReceiptNo?.text || fm.dsRepairReceiptInfo?.getColumn?.(0, 'serviceReceiptNo') || null;
                    sreHasInputs = !!(rec.edtSerialNo && fm?.divWork?.divServiceResultInfo?.cobPrimaryDefectCode);
                }
            }
            return {
                logged_in: true, screen,
                active_rna: sreLoadedRna, sre_ready: sreHasInputs,
                has_sre_tab: !!sreItem,
                has_rh_tab: frames.some(x => classify(x.frame) === 'REPAIR_HISTORY'),
            };
        }""")
        self.state.logged_in = bool(info.get("logged_in"))
        self.state.current_screen = info.get("screen", "OTHER")
        return info

    # ── GSFS Navigation ───────────────────────────────────────────────────

    async def _switch_to_repair_history(self) -> None:
        ok = await self._page.evaluate("""() => {
            const mdi = window.application?.mainframe?.mainVframeset?.workVframeset?.mdiFrameset;
            if (!mdi) return false;
            for (let i = 0; i < 20; i++) {
                const k = 'MENU' + String(i).padStart(5, '0');
                const f = mdi[k];
                if (!f) continue;
                const url = String(f.formurl || f._formurl || f.form?.divMain?.url || '');
                const title = String(f.titletext || f._titletext || '');
                const fm = f.form?.divMain || f.form;
                if (/RepairHistory|CN0101/i.test(url) || /Repair History/i.test(title) || fm?.divLeft?.meServiceReceiptNo) {
                    if (typeof f.setFocus === 'function') f.setFocus();
                    if (typeof mdi.setActiveFrame === 'function') mdi.setActiveFrame(f);
                    return true;
                }
            }
            return false;
        }""")
        if not ok:
            tab = self._page.locator('[id*="bottomFrame"][id*="tab_mdi"] div:has-text("Repair History")').first
            if await tab.count() > 0:
                await tab.click()
            else:
                raise RuntimeError("Repair History frame not found in GSFS.")
        await self.wait_for_ncd_idle(quiet_ms=350, timeout_s=10.0)

    async def _search_in_repair_history(self, rna_no: str) -> None:
        self._last_rpc_ts = asyncio.get_event_loop().time()
        triggered = await self._eval_json("""(rnaNo) => {
            const mdi = window.application?.mainframe?.mainVframeset?.workVframeset?.mdiFrameset;
            if (!mdi) return { ok: false, err: 'No mdiFrameset' };
            let rhForm = null;
            for (let i = 0; i < 20; i++) {
                const f = mdi['MENU' + String(i).padStart(5, '0')];
                if (!f) continue;
                const fm = f.form?.divMain || f.form;
                if (fm?.divLeft?.meServiceReceiptNo) { rhForm = fm; break; }
            }
            if (!rhForm) return { ok: false, err: 'RepairHistory form not found' };
            const me = rhForm.divLeft.meServiceReceiptNo;
            if (typeof me.set_value === 'function') me.set_value(rnaNo);
            if (typeof me.set_text === 'function') me.set_text(rnaNo);
            const domInput = document.querySelector('[id*="meServiceReceiptNo_input"]');
            if (domInput) {
                domInput.value = rnaNo;
                domInput.dispatchEvent(new Event('input', { bubbles: true }));
                domInput.dispatchEvent(new Event('change', { bubbles: true }));
            }
            if (typeof rhForm.divLeft_btnInquiry_onclick === 'function') {
                rhForm.divLeft_btnInquiry_onclick(rhForm.divLeft.btnInquiry || {}, {});
                return { ok: true };
            }
            if (rhForm.divLeft?.btnInquiry?.click) {
                rhForm.divLeft.btnInquiry.click();
                return { ok: true };
            }
            return { ok: false, err: 'Inquiry button not found' };
        }""", rna_no)

        if not triggered.get("ok"):
            raise RuntimeError(triggered.get("err", "Failed to trigger Repair History inquiry"))
        await self.wait_for_ncd_idle(quiet_ms=650, timeout_s=20.0, min_wait_ms=400)

        has_svc_btn = await self._page.evaluate("""() => {
            const mdi = window.application?.mainframe?.mainVframeset?.workVframeset?.mdiFrameset;
            for (let i = 0; i < 20; i++) {
                const f = mdi?.['MENU' + String(i).padStart(5, '0')];
                const fm = f?.form?.divMain || f?.form;
                if (fm?.divLeft?.meServiceReceiptNo) {
                    const btn = fm.divWork?.divBtn?.btnSVCResultEntry;
                    return !!(btn && btn.enable !== false);
                }
            }
            return false;
        }""")
        if not has_svc_btn:
            raise RuntimeError(f"No actionable ticket or SVC Result Entry disabled for {rna_no}.")

    async def _check_already_completed(self) -> bool:
        return await self._page.evaluate("""() => {
            const mdi = window.application?.mainframe?.mainVframeset?.workVframeset?.mdiFrameset;
            for (let i = 0; i < 20; i++) {
                const f = mdi?.['MENU' + String(i).padStart(5, '0')];
                const fm = f?.form?.divMain || f?.form;
                if (fm?.divLeft?.meServiceReceiptNo) {
                    const ds = fm.dsRepairOngoingStatus || fm.dsServiceList;
                    if (ds && ds.rowcount > 0) {
                        for (let r = 0; r < ds.rowcount; r++) {
                            const st = String(ds.getColumn(r, 'svcStatusName') || ds.getColumn(r, 'status') || '');
                            if (/^(Completed|Closed|Finished)$/i.test(st.trim())) return true;
                        }
                    }
                }
            }
            return false;
        }""")

    async def _open_service_result_entry(self, expected_rna: str) -> None:
        self._last_rpc_ts = asyncio.get_event_loop().time()
        opened = await self._page.evaluate("""() => {
            const mdi = window.application?.mainframe?.mainVframeset?.workVframeset?.mdiFrameset;
            for (let i = 0; i < 20; i++) {
                const f = mdi?.['MENU' + String(i).padStart(5, '0')];
                const fm = f?.form?.divMain || f?.form;
                if (fm?.divLeft?.meServiceReceiptNo) {
                    const btn = fm.divWork?.divBtn?.btnSVCResultEntry;
                    if (typeof fm.divWork_divBtn_btnSVCResultEntry_onclick === 'function') {
                        fm.divWork_divBtn_btnSVCResultEntry_onclick(btn || {}, {});
                        return true;
                    }
                    if (btn && typeof btn.click === 'function') { btn.click(); return true; }
                }
            }
            return false;
        }""")
        if not opened:
            btn = self._page.locator('[id*="btnSVCResultEntry"]').first
            await btn.click()

        loop = asyncio.get_event_loop()
        deadline = loop.time() + 35.0
        while loop.time() < deadline:
            portal = await self.refresh_portal_state()
            since_last = (loop.time() - self._last_rpc_ts) * 1000.0
            if (
                portal.get("screen") == "SERVICE_RESULT_ENTRY"
                and portal.get("sre_ready")
                and self.state.in_flight_ncd == 0
                and since_last >= 900
            ):
                return
            await asyncio.sleep(0.3)

        portal = await self.refresh_portal_state()
        if portal.get("has_sre_tab") and portal.get("sre_ready"):
            return
        raise RuntimeError("Timed out waiting for Service Result Entry to load.")

    # ── Code Sending ──────────────────────────────────────────────────────

    async def _send_happiness_code(self) -> None:
        """Click btnHappinessCode — GSFS sends the HP code SMS to the customer."""
        self._last_dialog_msg = None
        res = await self._eval_json("""() => {
            const app = window.nexacro?.getApplication?.() || window.application;
            let activeForm = app?.getActiveForm?.();
            if (!activeForm?.divWork) {
                const mdi = window.application?.mainframe?.mainVframeset?.workVframeset?.mdiFrameset;
                for (let i = 0; i < 20; i++) {
                    const k = 'MENU' + String(i).padStart(5, '0');
                    const fm = mdi?.[k]?.form?.divMain || mdi?.[k]?.form;
                    if (fm?.divWork?.divServiceReceiptInfo) { activeForm = fm; break; }
                }
            }
            const receiptInfo = activeForm?.divWork?.divServiceReceiptInfo;
            if (!receiptInfo) return { ok: false, error: 'divServiceReceiptInfo not found' };
            const existingCode = String(receiptInfo.edtHappinessCode?.value || '').trim();
            if (existingCode) return { ok: false, blocked: true, error: 'HP code already entered: ' + existingCode };
            const btn = receiptInfo.btnHappinessCode;
            if (!btn) return { ok: false, error: 'btnHappinessCode not found' };
            if (btn.enable === false || btn.visible === false) return { ok: false, blocked: true, error: 'btnHappinessCode is disabled/hidden' };
            if (typeof activeForm.divWork_divServiceReceiptInfo_btnHappinessCode_onclick === 'function') {
                activeForm.divWork_divServiceReceiptInfo_btnHappinessCode_onclick(btn, {});
            } else if (typeof btn.click === 'function') {
                btn.click();
            } else {
                return { ok: false, error: 'btnHappinessCode has no click handler' };
            }
            return { ok: true };
        }""")
        if not res.get("ok"):
            if res.get("blocked"):
                raise GSFSBlockedError(res.get("error") or "HP code send blocked by GSFS")
            raise RuntimeError(res.get("error") or "Failed to trigger btnHappinessCode")

        await asyncio.sleep(0.4)
        await self.wait_for_ncd_idle(quiet_ms=550, timeout_s=15.0, min_wait_ms=400)
        alert_msg = await self._dismiss_nexacro_alert(timeout_s=3.5)
        combined = f"{self._last_dialog_msg or ''} {alert_msg}".strip()
        if not combined:
            raise GSFSBlockedError("No GSFS popup after clicking HP code — already sent or not applicable")
        if re.search(r"error|fail|cannot|invalid|unable", combined, re.IGNORECASE) and not re.search(r"success", combined, re.IGNORECASE):
            raise RuntimeError(f"GSFS HP code alert: {combined}")

    async def _send_cancel_code(self) -> str:
        """Tick Cancel checkbox, pick Cancel Reason, trigger Cancellation Code SMS."""
        self._last_dialog_msg = None
        prep = await self._eval_json("""() => {
            const app = window.nexacro?.getApplication?.() || window.application;
            let activeForm = app?.getActiveForm?.();
            if (!activeForm?.divWork) {
                const mdi = window.application?.mainframe?.mainVframeset?.workVframeset?.mdiFrameset;
                for (let i = 0; i < 20; i++) {
                    const k = 'MENU' + String(i).padStart(5, '0');
                    const fm = mdi?.[k]?.form?.divMain || mdi?.[k]?.form;
                    if (fm?.divWork?.divServiceResultInfo) { activeForm = fm; break; }
                }
            }
            const resultInfo = activeForm?.divWork?.divServiceResultInfo;
            if (!resultInfo) return { ok: false, error: 'divServiceResultInfo not found' };
            if (!resultInfo.chkCancel || typeof activeForm.fncChkCancel !== 'function') {
                return { ok: false, error: 'Cancel checkbox controls not found' };
            }
            resultInfo.chkCancel.set_value('Y');
            activeForm.fncChkCancel();
            return { ok: true, checked: resultInfo.chkCancel.value, reasonEnabled: resultInfo.cobCancelReasonCode?.enable !== false };
        }""")
        if not prep.get("ok"):
            raise RuntimeError(prep.get("error") or "Failed to tick Cancel checkbox")
        await asyncio.sleep(0.3)
        if prep.get("checked") != "Y" or not prep.get("reasonEnabled"):
            alert_msg = await self._dismiss_nexacro_alert(timeout_s=1.5)
            raise GSFSBlockedError(alert_msg or "Cancel checkbox did not unlock Cancel Reason in GSFS")

        pick = await self._eval_json("""() => {
            const app = window.nexacro?.getApplication?.() || window.application;
            let activeForm = app?.getActiveForm?.();
            if (!activeForm?.divWork) {
                const mdi = window.application?.mainframe?.mainVframeset?.workVframeset?.mdiFrameset;
                for (let i = 0; i < 20; i++) {
                    const k = 'MENU' + String(i).padStart(5, '0');
                    const fm = mdi?.[k]?.form?.divMain || mdi?.[k]?.form;
                    if (fm?.divWork?.divServiceResultInfo) { activeForm = fm; break; }
                }
            }
            const cob = activeForm?.divWork?.divServiceResultInfo?.cobCancelReasonCode;
            if (!cob) return { ok: false, error: 'cobCancelReasonCode not found' };
            if (cob.enable === false) return { ok: false, blocked: true, error: 'Cancel Reason dropdown is disabled' };
            const ds = cob._innerdataset || cob.getInnerDataset?.();
            const options = [];
            if (ds && typeof ds.getRowCount === 'function') {
                const n = ds.getRowCount();
                const codeCol = cob.codecolumn || 'code';
                for (let i = 0; i < n; i++) {
                    const c = String(ds.getColumn(i, codeCol) || ds.getColumn(i, 0) || '').trim();
                    if (c && c !== 'C13' && c !== 'C17') options.push(c);
                }
            }
            const preferred = ['C18', 'C10', 'C48', 'C07', 'C08'];
            const chosen = preferred.find(p => options.includes(p)) || options[0] || 'C18';
            cob.set_value(chosen);
            if (typeof activeForm.cobCancelReasonCodeOnCloseUp === 'function') {
                activeForm.cobCancelReasonCodeOnCloseUp();
            } else if (typeof activeForm.divWork_divServiceResultInfo_cobCancelReasonCode_oncloseup === 'function') {
                activeForm.divWork_divServiceResultInfo_cobCancelReasonCode_oncloseup(cob, {});
            }
            return { ok: true, chosen };
        }""")
        if not pick.get("ok"):
            if pick.get("blocked"):
                raise GSFSBlockedError(pick.get("error") or "Cancel Reason dropdown blocked")
            raise RuntimeError(pick.get("error") or "Failed to pick Cancel Reason")

        await asyncio.sleep(0.3)
        await self.wait_for_ncd_idle(quiet_ms=450, timeout_s=12.0)

        cancel_btn = await self._eval_json("""() => {
            const app = window.nexacro?.getApplication?.() || window.application;
            let activeForm = app?.getActiveForm?.();
            if (!activeForm?.divWork) {
                const mdi = window.application?.mainframe?.mainVframeset?.workVframeset?.mdiFrameset;
                for (let i = 0; i < 20; i++) {
                    const k = 'MENU' + String(i).padStart(5, '0');
                    const fm = mdi?.[k]?.form?.divMain || mdi?.[k]?.form;
                    if (fm?.divWork?.divServiceReceiptInfo) { activeForm = fm; break; }
                }
            }
            const rec = activeForm?.divWork?.divServiceReceiptInfo;
            if (!rec) return { ok: false, error: 'divServiceReceiptInfo not found for cancel btn' };
            const btn = rec.btnCancelCode;
            if (!btn) return { ok: false, error: 'btnCancelCode not found' };
            if (btn.enable === false || btn.visible === false) return { ok: false, blocked: true, error: 'btnCancelCode is disabled/hidden' };
            if (typeof activeForm.divWork_divServiceReceiptInfo_btnCancelCode_onclick === 'function') {
                activeForm.divWork_divServiceReceiptInfo_btnCancelCode_onclick(btn, {});
            } else if (typeof btn.click === 'function') {
                btn.click();
            } else {
                return { ok: false, error: 'btnCancelCode has no click handler' };
            }
            return { ok: true };
        }""")
        if not cancel_btn.get("ok"):
            if cancel_btn.get("blocked"):
                raise GSFSBlockedError(cancel_btn.get("error") or "Cancel code button blocked")
            raise RuntimeError(cancel_btn.get("error") or "Failed to click btnCancelCode")

        await asyncio.sleep(0.4)
        await self.wait_for_ncd_idle(quiet_ms=550, timeout_s=15.0, min_wait_ms=400)
        alert_msg = await self._dismiss_nexacro_alert(timeout_s=3.5)
        combined = f"{self._last_dialog_msg or ''} {alert_msg}".strip()
        if not combined:
            raise GSFSBlockedError("No GSFS popup after clicking Cancel code — already sent or not applicable")
        if re.search(r"error|fail|cannot|invalid|unable", combined, re.IGNORECASE) and not re.search(r"success", combined, re.IGNORECASE):
            raise RuntimeError(f"GSFS Cancel code alert: {combined}")
        return pick.get("chosen", "")

    # ── Main Orchestration ────────────────────────────────────────────────

    async def send_code(self, rna_no: str, request_type: str) -> None:
        """
        Full flow: connect → navigate to RNA → send HP or Cancel code.
        Raises on any failure so the caller can mark the request FAILED.
        """
        async with self._lock:
            self.state.is_running = True
            try:
                self._log(f"Connecting to GSFS (port 9223)...", step="connecting")
                ok = await self.ensure_connected()
                if not ok:
                    raise RuntimeError(self.state.message)

                if not self.state.logged_in:
                    raise RuntimeError(f"GSFS not logged in (screen: {self.state.current_screen})")

                self._log(f"Switching to Repair History for {rna_no}...", step="repair_history")
                await self._switch_to_repair_history()

                self._log(f"Searching {rna_no} in Repair History...", step="searching")
                await self._search_in_repair_history(rna_no)

                if await self._check_already_completed():
                    raise GSFSBlockedError(f"{rna_no} is already Completed/Closed in GSFS")

                self._log(f"Opening Service Result Entry for {rna_no}...", step="opening_sre")
                await self._open_service_result_entry(rna_no)

                if request_type == "CANCEL":
                    self._log(f"Sending Cancel code for {rna_no}...", step="sending_cancel")
                    await self._send_cancel_code()
                    self._log(f"Cancel code sent for {rna_no}!", step="done")
                else:
                    self._log(f"Sending HP code for {rna_no}...", step="sending_hp")
                    await self._send_happiness_code()
                    self._log(f"HP code sent for {rna_no}!", step="done")

            finally:
                self.state.is_running = False


# Singleton
worker = CodeSenderWorker()
