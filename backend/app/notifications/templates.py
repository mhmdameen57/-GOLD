"""Arabic Telegram messages (HTML parse mode — every dynamic value is escaped).

Reason texts mirror frontend/assets/i18n/ar.json ("reason", "reject", "strategy", …); a test keeps
the two in sync so the bot and the web UI always say the same thing.
"""

import html
from datetime import datetime
from typing import Any

STRATEGY = {
    "ai_scalper": "سكالبينغ بالذكاء الاصطناعي",
    "structure_bounce": "ارتداد من الدعم/المقاومة مع الهيكل",
    "ict_sweep_ifvg": "منطقة اهتمام + كنس + IFVG + CISD",
    "ny_open_breakout": "كسر افتتاح نيويورك",
    "squeeze_breakout": "كسر انضغاط التذبذب",
    "sweep_bos": "كنس السيولة + كسر الهيكل (M1)",
    "news_momentum": "زخم ما بعد الأخبار",
    "sweep_reversal": "الكنس ثم الانعكاس",
    "daily_trend": "تتبّع الاتجاه اليومي",
    "trend_pullback": "الارتداد مع الاتجاه",
    "london_breakout": "كسر افتتاح لندن",
    "sr_bounce": "ارتداد الدعم/المقاومة",
    "rsi_divergence": "دايفرجنس RSI",
    "tsmom": "الزخم الزمني متعدد الآفاق (1/3/12 شهراً)",
    "asia_drift": "انجراف جلسة آسيا (شراء حتى افتتاح لندن)",
}
REASON = {
    "manual": "صفقة من تحليل Claude",
    "pending_order": "أمر {type} معلق",
    "ai_review": "مراجعة الذكاء الاصطناعي (ثقة {confidence}): {summary}",
    "ai_pending": "اقتراح بانتظار مراجعة الذكاء الاصطناعي",
    "trend_sideways": "سوق عرضي على {tf}",
    "htf_poi": "السعر في فجوة قيمة غير مملوءة على {tf}",
    "ltf_sweep": "كنس سيولة {side} على الإطار الصغير",
    "ifvg": "انعكاس فجوة القيمة (IFVG) على {tf}",
    "cisd": "تغيّر حالة التسليم (CISD) على {tf}",
    "trend_up": "اتجاه صاعد على {tf}",
    "trend_down": "اتجاه هابط على {tf}",
    "channel_breakout": "إغلاق خارج قناة {days} يوماً ({side})",
    "tsmom_signal": "درجة الزخم {score} على {days} يوماً",
    "momentum_regime": "زخم {months} شهراً في الاتجاه نفسه",
    "asia_drift": "شراء لجلسة آسيا وإغلاق عند افتتاح لندن",
    "long_trend": "إغلاق اليوم السابق فوق متوسط {days} يوماً",
    "liquidity_sweep": "كنس {side} النطاق الآسيوي ثم إغلاق داخله",
    "news_momentum": "زخم بعد صدور {event}",
    "m1_sweep": "كنس {side} سابق على M1 ثم رفضه",
    "structure_break": "إغلاق يكسر هيكل {tf}",
    "opening_range_break": "إغلاق خارج نطاق افتتاح نيويورك ({side})",
    "volatility_squeeze": "انضغاط التذبذب لمدة {bars} شمعة",
    "band_break": "إغلاق خارج نطاق بولينجر ({side})",
    "pullback_ema": "ارتداد من EMA {period}",
    "rsi_exit_oversold": "RSI خرج من منطقة التشبع البيعي",
    "rsi_exit_overbought": "RSI خرج من منطقة التشبع الشرائي",
    "asian_range_break": "كسر النطاق الآسيوي ({side})",
    "session_open": "افتتاح جلسة {session}",
    "support_touch": "لمس دعم قوي ({touches} لمسات)",
    "resistance_touch": "لمس مقاومة قوية ({touches} لمسات)",
    "bullish_engulfing": "شمعة ابتلاعية صاعدة",
    "bearish_engulfing": "شمعة ابتلاعية هابطة",
    "hammer": "شمعة مطرقة (رفض للهبوط)",
    "shooting_star": "شمعة الشهاب (رفض للصعود)",
    "rsi_divergence": "دايفرجنس RSI على {tf}",
    "rsi_pullback": "RSI عند {value} — تصحيح صحي",
}
REJECT = {
    "RISK_DAILY_LIMIT": "تم بلوغ حد الخسارة اليومي",
    "RISK_WEEKLY_LIMIT": "تم بلوغ حد الخسارة الأسبوعي",
    "RISK_MAX_OPEN": "تم بلوغ الحد الأقصى للصفقات المفتوحة",
    "RISK_MIN_RR": "العائد/المخاطرة أقل من الحد الأدنى",
    "FILTER_NEWS": "قريبة من خبر عالي التأثير",
    "FILTER_SPREAD": "السبريد مرتفع",
    "KILL_SWITCH": "إيقاف الطوارئ مفعّل",
    "DATA_STALE": "بيانات الأسعار متأخرة",
    "LATE_CANDLE": "شمعة فائتة قُيّمت بعد عودة المحرك: للسجل فقط",
    "AGENT_VETO": "رفضتها لجنة الوكلاء",
    "CONFLICT_OPPOSITE": "تعاكس صفقة أو إشارة مفتوحة في الاتجاه الآخر",
    "CONFLICT_SIMULTANEOUS": "إشارتان متعاكستان في اللحظة نفسها: أُلغيتا معاً",
    "EXPOSURE_DIRECTION_CAP": "تجاوز سقف المخاطرة المسموح في هذا الاتجاه",
    "RISK_BELOW_MIN_LOT": "الحساب أصغر من أدنى لوت",
    "RISK_NO_EQUITY": "لا يوجد رصيد كافٍ",
    "FILTER_SESSION": "خارج أوقات التداول المحددة",
    "PROP_DAILY_LIMIT": "الحساب الممول: بلوغ حد الخسارة اليومي",
    "PROP_TOTAL_LIMIT": "الحساب الممول: بلوغ الحد الأقصى للخسارة",
    "PROP_NO_STOP": "الحساب الممول: صفقة مفتوحة بلا وقف خسارة",
    "PROP_CONSISTENCY": "الحساب الممول: بلوغ سقف ربح اليوم (درجة الاتساق)",
    "PROP_TARGET_REACHED": "الحساب الممول: تحقق هدف الربح لهذه المرحلة",
}
SESSION = {"asia": "آسيا", "london": "لندن", "new_york": "نيويورك"}
SIDE = {"high": "القمة", "low": "القاع", "bullish": "صاعد", "bearish": "هابط"}
OUTCOME = {
    "sl": "وقف الخسارة",
    "be": "تعادل بعد الهدف 1",
    "tp1": "الهدف 1",
    "tp2": "الهدف 2",
    "timeout": "انتهاء المدة",
    "manual": "إغلاق يدوي",
}
EXEC_ERROR = {
    "BROKER_DISCONNECTED": "لا يوجد اتصال بالوسيط",
    "ACCOUNT_NETTING": "حساب netting: المنصة تدير كل صفقة كمركز مستقل وتحتاج حساب hedging",
    "EXECUTION_BUSY": "تنفيذ آخر قيد الإرسال الآن، أعد المحاولة بعد لحظات",
    "CONFLICT_OPPOSITE": "تعاكس صفقة أو إشارة مفتوحة في الاتجاه الآخر",
    "EXPOSURE_DIRECTION_CAP": "تجاوز سقف المخاطرة المسموح في هذا الاتجاه",
    "KILL_SWITCH": "إيقاف الطوارئ مفعّل",
    "TRADE_DISABLED": "التداول غير مسموح على الحساب (كلمة مرور المستثمر؟ Algo Trading مغلق؟)",
    "MARKET_CLOSED": "السوق مغلق",
    "INVALID_STOPS": "وقف الخسارة أو الهدف قريب جداً من السعر",
    "INVALID_VOLUME": "حجم غير مقبول لدى الوسيط",
    "NO_MONEY": "الهامش غير كافٍ",
    "PRICE_CHANGED": "تغيّر السعر أثناء التنفيذ",
    "PRICE_MOVED": "ابتعد السعر عن نقطة الدخول",
    "REJECTED": "رفض الوسيط الأمر",
    "UNKNOWN": "نتيجة غير معروفة — تجري المطابقة مع الوسيط",
    "EXECUTION_DISABLED": "وضع التنفيذ: إشارات فقط",
    "NOT_ELIGIBLE": "الاستراتيجية غير مؤهلة للتنفيذ الآلي",
    "SIGNAL_NOT_ACTIVE": "الإشارة لم تعد نشطة",
    "SIGNAL_EXPIRED": "انتهت صلاحية الإشارة",
    "LIVE_NOT_ALLOWED": "الحسابات الحقيقية غير مسموحة في هذه المرحلة",
}
DISCLAIMER = "⚠️ للمساعدة في القرار فقط — ليست نصيحة مالية."

e = html.escape


def _price(v: float | None) -> str:
    return "—" if v is None else f"{v:.2f}"


def _time(iso: str | None) -> str:
    if not iso:
        return "—"
    return datetime.fromisoformat(iso).strftime("%Y-%m-%d %H:%M UTC")


def reason_text(code: str, params: dict[str, Any] | None = None) -> str:
    params = dict(params or {})
    if "session" in params:
        params["session"] = SESSION.get(str(params["session"]), params["session"])
    if "side" in params:
        params["side"] = SIDE.get(str(params["side"]), params["side"])
    template = REASON.get(code, code)
    try:
        return template.format(**params)
    except (KeyError, IndexError):
        return template


def signal_message(s: dict[str, Any]) -> str:
    buy = s["direction"] == "BUY"
    head = f"{'🟢 إشارة شراء' if buy else '🔴 إشارة بيع'} — XAU/USD · {e(s['timeframe'])}"
    tps = s.get("take_profits") or []
    lines = [
        f"<b>{head}</b>",
        f"الاستراتيجية: {e(STRATEGY.get(s.get('strategy', ''), s.get('strategy', '')))}",
        "",
        f"الدخول: <b>{_price(s['entry'])}</b> ({'سوق' if s.get('entry_type') == 'MARKET' else e(s.get('entry_type', ''))})",
        f"وقف الخسارة: {_price(s['stop_loss'])}",
        " · ".join(f"الهدف {i + 1}: {_price(tp)}" for i, tp in enumerate(tps)),
        f"العائد/المخاطرة: {s['risk_reward']:.2f} · الثقة: {round(s['confidence'] * 100)}%",
    ]
    if s.get("lots"):
        lines.append(f"الحجم المقترح: {s['lots']:.2f} لوت (مخاطرة ${s['risk_amount']:.2f})")
    reasons = s.get("reasons") or []
    if reasons:
        lines += [
            "",
            "<b>لماذا؟</b>",
            *(f"• {e(reason_text(r['code'], r.get('params')))}" for r in reasons),
        ]
    lines += ["", f"صالحة حتى {_time(s.get('valid_until'))}", DISCLAIMER]
    return "\n".join(lines)


def outcome_message(s: dict[str, Any]) -> str:
    r = s.get("result_r") or 0.0
    icon = "✅" if r > 0 else ("➖" if r == 0 else "❌")
    direction = "شراء" if s["direction"] == "BUY" else "بيع"
    return (
        f"{icon} <b>نتيجة إشارة {direction}</b> · {e(s['timeframe'])} · {_time(s.get('candle_time'))}\n"
        f"الخروج: {e(OUTCOME.get(s.get('outcome') or '', s.get('outcome') or ''))} · النتيجة: <b>{r:+.2f}R</b>"
    )


def alert_message(event_type: str, data: dict[str, Any]) -> str | None:
    if event_type == "data.stale":
        return f"🚨 <b>توقف تدفق الأسعار</b>\nآخر سعر: {_time(data.get('last_tick'))}\nتم تعليق الإشارات حتى عودة البيانات."
    if event_type == "data.recovered":
        return "✅ عادت أسعار الذهب إلى التدفق، واستؤنفت الإشارات."
    if event_type == "killswitch.changed":
        if data.get("active"):
            extra = "\nسيتم إغلاق كل الصفقات المفتوحة." if data.get("close_positions") else ""
            return (
                f"⛔ <b>تم تفعيل إيقاف الطوارئ</b> بواسطة {e(str(data.get('changed_by')))}.{extra}"
            )
        return f"▶️ تم استئناف التداول بواسطة {e(str(data.get('changed_by')))}."
    if event_type == "strategy.unhealthy":
        name = STRATEGY.get(data.get("strategy", ""), data.get("strategy", ""))
        return (
            f"⚠️ <b>أداء {e(name)} تراجع</b>\n"
            f"Profit Factor لآخر {data.get('window')} إشارة: {data.get('profit_factor')} "
            f"(الحد {data.get('min_profit_factor')}).\nتم إيقاف التنفيذ الآلي لهذه الاستراتيجية."
        )
    if event_type == "strategy.recovered":
        name = STRATEGY.get(data.get("strategy", ""), data.get("strategy", ""))
        return f"✅ تحسّن أداء {e(name)} (PF {data.get('profit_factor')}). التنفيذ الآلي يبقى متوقفاً حتى تعيد تفعيله."
    if event_type == "ai.budget_exceeded":
        return (
            f"💸 <b>بلغت تكلفة الذكاء الاصطناعي سقفها الشهري</b> "
            f"(${data.get('spent', 0):.2f} من ${data.get('budget', 0):.2f}).\n"
            "توقفت الاستدعاءات غير الأساسية حتى بداية الشهر؛ الشروحات والتقارير تعمل بالقوالب."
        )
    if event_type == "execution.orphan":
        tickets = "، ".join(f"#{t}" for t in data.get("tickets") or [])
        return f"⚠️ <b>صفقة على الحساب لا تعرفها المنصة</b>: {e(tickets)}\nلن تُدار آلياً — راجعها في MT5."
    if event_type == "execution.worker_error":
        return (
            "⚠️ <b>خطأ غير متوقع في عامل التنفيذ</b>\n"
            f"<code>{e(str(data.get('error', ''))[:300])}</code>\n"
            "يعيد الاتصال ويطابق الصفقات تلقائياً. إن تكرر التنبيه فراجع السجلات والصفقات المفتوحة في MT5."
        )
    if event_type == "risk.limit_reached":
        return f"🛑 <b>{e(REJECT.get(data.get('reason', ''), data.get('reason', '')))}</b>\nلن تُعتمد إشارات جديدة حتى بداية الفترة التالية."
    return None


def execution_result_message(data: dict[str, Any]) -> str:
    ex = data.get("execution") or {}
    if data.get("ok"):
        side = "شراء" if ex.get("side") == "BUY" else "بيع"
        return (
            f"⚡ <b>تم تنفيذ {side}</b> على {e(str(ex.get('account')))}\n"
            f"الحجم: {ex.get('lots'):.2f} لوت · السعر: {_price(ex.get('fill_price'))}\n"
            f"وقف الخسارة: {_price(ex.get('stop_loss'))} · التذكرة #{e(str(ex.get('ticket')))}"
        )
    code = str(data.get("code") or "")
    return f"❌ <b>لم يتم التنفيذ</b>: {e(EXEC_ERROR.get(code, REJECT.get(code, code)))}"


def execution_closed_message(ex: dict[str, Any]) -> str:
    pnl = ex.get("pnl") or 0.0
    icon = "✅" if pnl > 0 else ("➖" if pnl == 0 else "❌")
    reason = {
        "broker": "الوسيط (وقف/هدف)",
        "manual": "يدوي",
        "kill_switch": "إيقاف الطوارئ",
        "ai_exit": "الذكاء الاصطناعي (سبب الدخول انتهى)",
        "timeout": "انتهاء المدة (لم تصل للهدف الأول)",
        "prop_limit": "حد الحساب الممول",
        "prop_target": "هدف المرحلة",
    }
    why = reason.get(ex.get("close_reason") or "", ex.get("close_reason") or "")
    return (
        f"{icon} <b>أُغلقت الصفقة #{e(str(ex.get('ticket')))}</b> · {e(why)}\n"
        f"الربح/الخسارة المحققة: <b>{pnl:+,.2f}$</b>"
    )


def daily_report_message(r: dict[str, Any]) -> str:
    return f"🗞 <b>تقرير الذهب الصباحي — {e(r.get('day', ''))}</b>\n\n{e(r.get('text', ''))}"


def learning_report_message(r: dict[str, Any]) -> str:
    return f"🧠 <b>تقرير التعلّم الأسبوعي — السكالبينغ الذكي</b>\n\n{e(r.get('text', ''))}"


def status_message(
    *,
    kill_active: bool,
    strategies: list[str],
    open_positions: int,
    today_pnl: float,
    balance: float,
    last_signal: str | None,
) -> str:
    return "\n".join(
        [
            "<b>حالة المنصة</b>",
            f"إيقاف الطوارئ: {'⛔ مفعّل' if kill_active else '✅ غير مفعّل'}",
            f"الاستراتيجيات المفعّلة: {e('، '.join(STRATEGY.get(s, s) for s in strategies) or 'لا شيء')}",
            f"الحساب الورقي: ${balance:,.2f} · اليوم {today_pnl:+,.2f}$",
            f"صفقات مفتوحة: {open_positions}",
            f"آخر إشارة: {_time(last_signal)}",
        ]
    )


NOT_LINKED = (
    "هذه المحادثة غير مرتبطة بالمنصة. أنشئ رمز ربط من الإعدادات ثم أرسل /start &lt;الرمز&gt;."
)

HELP = "\n".join(
    [
        "<b>أوامر البوت</b>",
        "/status — حالة المنصة",
        "/signals — آخر الإشارات النشطة",
        "/stop — إيقاف الطوارئ (مع تأكيد)",
        "/resume — استئناف التداول (مع تأكيد)",
        "/help — هذه القائمة",
    ]
)
