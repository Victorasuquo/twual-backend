"""Branded Twual email templates: subject, preheader, HTML and plain text for each template.

The HTML is table-based with inline CSS so it renders in Gmail, Outlook and Apple Mail. Every
value from a caller is escaped with `html.escape`, and links must be http(s) or they fall back to
the frontend home page. Owned by workstream B; `app.notify.send_template` is the only caller.
"""

from __future__ import annotations

import html
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .config import get_settings

LAGOS = ZoneInfo("Africa/Lagos")

# Brand tokens, taken from twual-frontend/src/styles.css.
INK = "#17221c"
PAPER = "#f3efe5"
CARD = "#fffaf0"
GREEN = "#184d38"
YELLOW = "#e7b92d"
MUTED = "#667067"
LINE = "#d9d5cb"
FONT = "'Avenir Next','Helvetica Neue',Helvetica,Arial,sans-serif"
MONO = "'DM Mono',Menlo,Consolas,monospace"

TRANSACTIONAL = "transactional"
NON_TRANSACTIONAL_CATEGORIES = ("opportunity_digest", "deadline_reminders", "source_updates")

# The preference category each template belongs to. Decisions about a Runner's own account or
# Source are transactional and always delivered; reminders and digests honour opt-outs.
TEMPLATE_CATEGORIES: dict[str, str] = {
    "verify_email": TRANSACTIONAL,
    "password_reset": TRANSACTIONAL,
    "welcome": TRANSACTIONAL,
    "source_invite": TRANSACTIONAL,
    "org_verified": TRANSACTIONAL,
    "org_rejected": TRANSACTIONAL,
    "opportunity_approved": TRANSACTIONAL,
    "opportunity_rejected": TRANSACTIONAL,
    "deadline_reminder": "deadline_reminders",
    "application_reminder": "deadline_reminders",
    "tracker_reminder": "deadline_reminders",
    "weekly_digest": "opportunity_digest",
    "quota_reset": "opportunity_digest",
}

CATEGORY_LABELS = {
    "opportunity_digest": "weekly picks and new-picks nudges",
    "deadline_reminders": "deadline and application reminders",
    "source_updates": "Source updates",
}


@dataclass(frozen=True)
class RenderedEmail:
    subject: str
    preheader: str
    html: str
    text: str


class UnknownTemplate(KeyError):
    pass


def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def frontend(path: str = "") -> str:
    return get_settings().frontend_url.rstrip("/") + path


def safe_link(value: Any, fallback: str | None = None) -> str:
    """Return the link if it is an absolute http(s) URL, otherwise a safe frontend fallback."""
    raw = str(value or "").strip()
    try:
        parts = urlsplit(raw)
    except ValueError:
        parts = None
    if parts and parts.scheme in {"http", "https"} and parts.netloc:
        return raw
    if raw.startswith("/") and not raw.startswith("//"):
        return frontend(raw)
    return fallback or frontend("/app")


def format_deadline(value: Any) -> str:
    """Human date in Lagos time, e.g. 'Fri 9 Jan 2026'. Unparseable strings pass through."""
    if value is None or value == "":
        return "Rolling deadline"
    moment: datetime | date
    if isinstance(value, date):  # datetime is a date subclass
        moment = value
    else:
        try:
            moment = datetime.fromisoformat(str(value))
        except ValueError:
            return str(value)
    if isinstance(moment, datetime):
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        moment = moment.astimezone(LAGOS)
    return f"{moment:%a} {moment.day} {moment:%b %Y}"


def first_name(context: dict[str, Any]) -> str:
    name = str(context.get("name") or "").strip()
    return name.split()[0] if name else "there"


# ---------------------------------------------------------------------------------------------
# Layout
# ---------------------------------------------------------------------------------------------

def _button(label: str, url: str) -> str:
    return (
        '<table role="presentation" border="0" cellspacing="0" cellpadding="0" style="margin:28px 0 8px;">'
        f'<tr><td align="center" bgcolor="{YELLOW}" style="border-radius:999px;background:{YELLOW};">'
        f'<a href="{esc(url)}" target="_blank" style="display:inline-block;padding:14px 26px;font-family:{FONT};'
        f'font-size:15px;font-weight:700;line-height:1.2;color:{INK};text-decoration:none;border-radius:999px;">'
        f"{esc(label)} &rarr;</a></td></tr></table>"
    )


def _paragraph(text_html: str) -> str:
    return f'<p style="margin:0 0 16px;font-family:{FONT};font-size:16px;line-height:1.6;color:{INK};">{text_html}</p>'


def _item_rows(items: list[dict[str, Any]], *, show_org: bool) -> str:
    rows = []
    for item in items:
        title = esc(item.get("title") or "Opportunity")
        link = esc(safe_link(item.get("link")))
        meta = []
        if show_org and item.get("org_name"):
            meta.append(esc(item.get("org_name")))
        meta.append("Closes " + esc(format_deadline(item.get("deadline"))) if item.get("deadline") else "Rolling deadline")
        rows.append(
            f'<tr><td style="padding:14px 0;border-top:1px solid {LINE};">'
            f'<a href="{link}" target="_blank" style="font-family:{FONT};font-size:16px;font-weight:700;line-height:1.35;color:{GREEN};text-decoration:none;">{title}</a>'
            f'<div style="margin-top:4px;font-family:{MONO};font-size:12px;line-height:1.5;color:{MUTED};">{" &middot; ".join(meta)}</div>'
            "</td></tr>"
        )
    return (
        '<table role="presentation" width="100%" border="0" cellspacing="0" cellpadding="0" style="margin:8px 0 0;">'
        + "".join(rows)
        + f'<tr><td style="border-top:1px solid {LINE};font-size:0;line-height:0;">&nbsp;</td></tr></table>'
    )


def _layout(*, preheader: str, kicker: str, heading: str, body_html: str, cta_label: str, cta_url: str, reason: str, unsubscribe_url: str | None, manage_url: str | None) -> str:
    footer_links = []
    if unsubscribe_url:
        footer_links.append(f'<a href="{esc(unsubscribe_url)}" target="_blank" style="color:{GREEN};text-decoration:underline;">Unsubscribe</a>')
    if manage_url:
        footer_links.append(f'<a href="{esc(manage_url)}" target="_blank" style="color:{GREEN};text-decoration:underline;">Email preferences</a>')
    links_html = f'<p style="margin:0 0 10px;">{" &nbsp;&middot;&nbsp; ".join(footer_links)}</p>' if footer_links else ""
    # Padding after the preheader stops clients pulling body text into the inbox preview.
    spacer = "&#847;&zwnj;&nbsp;" * 40
    return f"""<!DOCTYPE html>
<html lang="en" xmlns="http://www.w3.org/1999/xhtml">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="x-apple-disable-message-reformatting">
<meta name="color-scheme" content="light">
<meta name="supported-color-schemes" content="light">
<title>{esc(heading)}</title>
<!--[if mso]><style>table,td,a,p,div{{font-family:Arial,sans-serif!important;}}</style><![endif]-->
</head>
<body style="margin:0;padding:0;background:{PAPER};-webkit-text-size-adjust:100%;-ms-text-size-adjust:100%;">
<div style="display:none;max-height:0;max-width:0;overflow:hidden;opacity:0;mso-hide:all;font-size:1px;line-height:1px;color:{PAPER};">{esc(preheader)}{spacer}</div>
<table role="presentation" width="100%" border="0" cellspacing="0" cellpadding="0" bgcolor="{PAPER}" style="background:{PAPER};">
<tr><td align="center" style="padding:28px 12px;">
<table role="presentation" width="100%" border="0" cellspacing="0" cellpadding="0" style="max-width:560px;">
<tr><td style="padding:0 8px 20px;">
<table role="presentation" border="0" cellspacing="0" cellpadding="0"><tr>
<td width="26" height="26" align="center" valign="middle" bgcolor="{GREEN}" style="width:26px;height:26px;background:{GREEN};border-radius:50% 50% 50% 3px;font-family:{FONT};font-size:16px;font-weight:800;line-height:26px;color:{PAPER};">t</td>
<td style="padding-left:9px;font-family:{FONT};font-size:21px;font-weight:700;letter-spacing:-1px;color:{INK};">twual</td>
</tr></table>
</td></tr>
<tr><td bgcolor="{CARD}" style="background:{CARD};border:1px solid {LINE};border-radius:16px;padding:32px 28px;">
<p style="margin:0 0 14px;font-family:{MONO};font-size:11px;letter-spacing:2px;text-transform:uppercase;color:{GREEN};">{esc(kicker)}</p>
<h1 style="margin:0 0 20px;font-family:{FONT};font-size:28px;font-weight:700;line-height:1.15;letter-spacing:-0.5px;color:{INK};">{esc(heading)}</h1>
{body_html}
{_button(cta_label, cta_url)}
<p style="margin:14px 0 0;font-family:{FONT};font-size:12px;line-height:1.5;color:{MUTED};">Button not working? Paste this link into your browser:<br><a href="{esc(cta_url)}" target="_blank" style="color:{GREEN};word-break:break-all;">{esc(cta_url)}</a></p>
</td></tr>
<tr><td style="padding:22px 8px 0;font-family:{FONT};font-size:12px;line-height:1.6;color:{MUTED};">
<p style="margin:0 0 10px;">{esc(reason)}</p>
{links_html}<p style="margin:0;">Twual, Lagos, Nigeria</p>
</td></tr>
</table>
</td></tr>
</table>
</body>
</html>"""


def _text(*, heading: str, lines: list[str], cta_label: str, cta_url: str, reason: str, unsubscribe_url: str | None, manage_url: str | None) -> str:
    parts = ["TWUAL", "", heading, "", *lines, "", f"{cta_label}: {cta_url}", "", "--", reason]
    if unsubscribe_url:
        parts.append(f"Unsubscribe: {unsubscribe_url}")
    if manage_url:
        parts.append(f"Email preferences: {manage_url}")
    parts.append("Twual, Lagos, Nigeria")
    return "\n".join(parts) + "\n"


@dataclass
class _Spec:
    subject: str
    preheader: str
    kicker: str
    heading: str
    paragraphs: list[str]  # plain text; escaped on render
    cta_label: str
    cta_url: str
    reason: str
    items: list[dict[str, Any]] | None = None
    show_org: bool = False


def _verify_email(c: dict[str, Any]) -> _Spec:
    return _Spec("Confirm your email for Twual", "One tap to confirm your email and start your Line.", "Confirm your email", f"Hi {first_name(c)}, confirm your email",
                 ["Confirm this address so we can send you deadline reminders and keep your account secure.", "The link works once and expires soon."],
                 "Confirm email", safe_link(c.get("link")), "You got this email because this address was used to create a Twual account. If that wasn't you, you can ignore it.")


def _password_reset(c: dict[str, Any]) -> _Spec:
    return _Spec("Reset your Twual password", "Use this link to choose a new password.", "Password reset", f"Hi {first_name(c)}, reset your password",
                 ["We got a request to reset the password on your Twual account. Choose a new one with the button below.", "The link works once and expires soon. If you didn't ask for this, ignore this email and your password stays the same."],
                 "Choose a new password", safe_link(c.get("link")), "You got this email because a password reset was requested for your Twual account.")


def _welcome(c: dict[str, Any]) -> _Spec:
    return _Spec(f"Welcome to Twual, {first_name(c)}", "Your Line of verified opportunities is ready.", "Welcome to Twual", f"Welcome, {first_name(c)}. Your Line is ready.",
                 ["Twual brings verified scholarships, fellowships, jobs and grants into one ranked Line, matched to you.", "Lock the ones you like, track each Move, and we'll remind you before deadlines close."],
                 "Open your Line", safe_link(c.get("link"), frontend("/app")), "You got this email because you just created a Twual account.")


def _source_invite(c: dict[str, Any]) -> _Spec:
    org, inviter, role = c.get("org_name") or "an organisation", c.get("inviter_name") or "A teammate", c.get("role") or "member"
    return _Spec(f"{inviter} invited you to {org} on Twual", f"Join {org} as {role} and post verified opportunities.", "Source invitation", f"Join {org} on Twual",
                 [f"{inviter} invited you to help manage {org} on Twual as {role}.", "Accept to post opportunities and reels and see how Runners respond. The invitation expires in 7 days."],
                 "Accept invitation", safe_link(c.get("link"), frontend("/partners")), f"You got this email because {inviter} invited this address to {org} on Twual. If you weren't expecting it, you can ignore it.")


def _org_verified(c: dict[str, Any]) -> _Spec:
    org = c.get("org_name") or "Your organisation"
    paragraphs = [f"Good news: {org} is now a Verified Source on Twual.", "Everything you post from now on publishes straight away with the Verified Source label."]
    if c.get("reason"):
        paragraphs.append(f"Note from the Trustcore team: {c.get('reason')}")
    return _Spec(f"{org} is verified on Twual", "Your posts now publish instantly as a Verified Source.", "Trustcore decision", f"{org} is verified", paragraphs,
                 "Open your dashboard", safe_link(c.get("link"), frontend("/partners/dashboard")), f"You got this email because you manage {org} on Twual.")


def _org_rejected(c: dict[str, Any]) -> _Spec:
    org = c.get("org_name") or "your organisation"
    paragraphs = [f"We couldn't verify {org} yet."]
    paragraphs.append(f"Reason: {c.get('reason')}" if c.get("reason") else "We need a little more evidence before we can verify it.")
    paragraphs.append("Update your details or evidence and we'll review it again.")
    return _Spec(f"We couldn't verify {org} yet", "Here's what we need before we can verify your organisation.", "Trustcore decision", f"{org} isn't verified yet", paragraphs,
                 "Review your details", safe_link(c.get("link"), frontend("/partners/dashboard")), f"You got this email because you manage {org} on Twual.")


def _opportunity_approved(c: dict[str, Any]) -> _Spec:
    title, org = c.get("title") or "Your opportunity", c.get("org_name") or "your organisation"
    paragraphs = [f"{title} from {org} passed Trustcore review and is now live on The Line."]
    if c.get("reason"):
        paragraphs.append(f"Note from the Trustcore team: {c.get('reason')}")
    return _Spec(f"Live on Twual: {title}", "Your opportunity is now live on The Line.", "Opportunity approved", "Your opportunity is live", paragraphs,
                 "View opportunity", safe_link(c.get("link"), frontend("/partners/dashboard")), f"You got this email because you posted this opportunity for {org} on Twual.")


def _opportunity_rejected(c: dict[str, Any]) -> _Spec:
    title, org = c.get("title") or "Your opportunity", c.get("org_name") or "your organisation"
    paragraphs = [f"{title} from {org} wasn't approved for The Line."]
    paragraphs.append(f"Reason: {c.get('reason')}" if c.get("reason") else "It didn't meet our Trustcore guidelines.")
    paragraphs.append("Make the changes and submit it again.")
    return _Spec(f"Changes needed: {title}", "Your opportunity needs changes before it can go live.", "Opportunity review", "Your opportunity needs changes", paragraphs,
                 "Open your dashboard", safe_link(c.get("link"), frontend("/partners/dashboard")), f"You got this email because you posted this opportunity for {org} on Twual.")


def _deadline_reminder(c: dict[str, Any]) -> _Spec:
    items = list(c.get("items") or [])
    if len(items) == 1:
        subject = f"Closing soon: {items[0].get('title') or 'one of your Locks'}"
        heading = "One of your Locks is closing soon"
    else:
        subject = f"{len(items)} of your Locks close soon"
        heading = f"{len(items)} of your Locks are closing soon"
    return _Spec(subject, "Don't let these slip. Finish your applications before they close.", "Deadline reminder", heading,
                 [f"Hi {first_name(c)}, these opportunities you Locked close soon."],
                 "Open your Locker", safe_link(c.get("link"), frontend("/app")), "You got this email because you Locked these opportunities and have deadline reminders turned on.",
                 items=items)


def _application_reminder(c: dict[str, Any]) -> _Spec:
    title, days = c.get("title") or "your application", c.get("days") or 3
    return _Spec(f"Finish your application: {title}", f"You started this {days} days ago. A few minutes could get it done.", "Application reminder", "Finish your application",
                 [f"Hi {first_name(c)}, you started your application for {title} {days} days ago.", "Pick up where you left off, then mark the Move as submitted."],
                 "Continue application", safe_link(c.get("link"), frontend("/app")), "You got this email because you have an application in progress on Twual and reminders turned on.")


def _tracker_reminder(c: dict[str, Any]) -> _Spec:
    title = c.get("title") or "your application"
    deadline = c.get("deadline")
    closes = f"It closes on {format_deadline(deadline)}." if deadline else "Check the official site for the latest deadline."
    stage = {"planned": "planned", "started": "in progress", "submitted": "submitted"}.get(str(c.get("status") or ""), "on your tracker")
    return _Spec(f"Reminder: {title}", f"The reminder you set for {title}.", "Tracker reminder", "Your reminder is here",
                 [f"Hi {first_name(c)}, you asked us to remind you about {title}. It is {stage} on your tracker.", closes],
                 "Open your tracker", safe_link(c.get("link"), frontend("/app/tracker")), "You got this email because you set a reminder on Twual and reminders are turned on.")


def _weekly_digest(c: dict[str, Any]) -> _Spec:
    items = list(c.get("items") or [])
    return _Spec("Your top picks on Twual this week", f"{len(items)} verified opportunities picked for you this week.", "This week on Twual", "Your top picks this week",
                 [f"Hi {first_name(c)}, here are this week's best matches, closing-soon first."],
                 "See your Line", safe_link(c.get("link"), frontend("/app")), "You got this email because you have weekly picks turned on.", items=items, show_org=True)


def _quota_reset(c: dict[str, Any]) -> _Spec:
    limit = get_settings().free_daily_opportunity_limit
    return _Spec(f"Your {limit} new picks are ready", f"Your Line refreshed overnight with {limit} new opportunities.", "New picks", f"Your {limit} new picks are ready",
                 [f"Hi {first_name(c)}, your Line has refreshed. You can open {limit} new opportunities today.", "Want no daily limit? Twual Pro is unlimited."],
                 "Open your Line", safe_link(c.get("link"), frontend("/app")), "You got this email because you reached your daily picks yesterday and have Twual nudges turned on.")


TEMPLATES: dict[str, Callable[[dict[str, Any]], _Spec]] = {
    "verify_email": _verify_email,
    "password_reset": _password_reset,
    "welcome": _welcome,
    "source_invite": _source_invite,
    "org_verified": _org_verified,
    "org_rejected": _org_rejected,
    "opportunity_approved": _opportunity_approved,
    "opportunity_rejected": _opportunity_rejected,
    "deadline_reminder": _deadline_reminder,
    "application_reminder": _application_reminder,
    "tracker_reminder": _tracker_reminder,
    "weekly_digest": _weekly_digest,
    "quota_reset": _quota_reset,
}


def template_category(template: str) -> str:
    return TEMPLATE_CATEGORIES.get(template, TRANSACTIONAL)


def render(template: str, context: dict[str, Any], *, unsubscribe_url: str | None = None, manage_url: str | None = None) -> RenderedEmail:
    """Render a template. Raises UnknownTemplate for names not in TEMPLATES."""
    builder = TEMPLATES.get(template)
    if builder is None:
        raise UnknownTemplate(template)
    spec = builder(context or {})
    body_html = "".join(_paragraph(esc(paragraph)) for paragraph in spec.paragraphs)
    text_lines = list(spec.paragraphs)
    if spec.items:
        body_html += _item_rows(spec.items, show_org=spec.show_org)
        for item in spec.items:
            meta = [str(item.get("org_name"))] if spec.show_org and item.get("org_name") else []
            meta.append("Closes " + format_deadline(item.get("deadline")) if item.get("deadline") else "Rolling deadline")
            text_lines += ["", f"- {item.get('title') or 'Opportunity'} ({', '.join(meta)})", f"  {safe_link(item.get('link'))}"]
    html_doc = _layout(preheader=spec.preheader, kicker=spec.kicker, heading=spec.heading, body_html=body_html, cta_label=spec.cta_label, cta_url=spec.cta_url,
                       reason=spec.reason, unsubscribe_url=unsubscribe_url, manage_url=manage_url)
    text = _text(heading=spec.heading, lines=text_lines, cta_label=spec.cta_label, cta_url=spec.cta_url, reason=spec.reason, unsubscribe_url=unsubscribe_url, manage_url=manage_url)
    # Subjects are plain text headers: strip newlines so a title can't inject headers.
    subject = " ".join(spec.subject.split())[:200]
    return RenderedEmail(subject=subject, preheader=spec.preheader, html=html_doc, text=text)
