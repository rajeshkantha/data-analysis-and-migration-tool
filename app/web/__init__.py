import json
from pathlib import Path
from urllib.parse import urlencode

from fastapi import HTTPException
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from ..engine.keys import NORMALISATION_LABELS, display_key, format_strategies, short_strategy

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

STATUS_CLASSES = {
    "MATCHED": "bg-green-100 text-green-800",
    "MISSING_IN_TARGET": "bg-red-100 text-red-800",
    "FILE_EXISTS_LINK_MISSING": "bg-purple-100 text-purple-800",
    "PARENT_MISSING": "bg-orange-100 text-orange-800",
    "DUPLICATE_IN_SOURCE": "bg-yellow-100 text-yellow-800",
    "AMBIGUOUS_IN_TARGET": "bg-yellow-100 text-yellow-800",
    "KEY_EMPTY": "bg-slate-200 text-slate-700",
    "EXTRA_IN_TARGET": "bg-blue-100 text-blue-800",
    "CONNECTED": "bg-green-100 text-green-800",
    "COMPLETED": "bg-green-100 text-green-800",
    "RUNNING": "bg-blue-100 text-blue-800",
    "PENDING": "bg-slate-200 text-slate-700",
    "NOT_CONNECTED": "bg-slate-200 text-slate-700",
    "NEEDS_REAUTH": "bg-yellow-100 text-yellow-800",
    "CANCELLED": "bg-yellow-100 text-yellow-800",
    "FAILED": "bg-red-100 text-red-800",
    "ERROR": "bg-red-100 text-red-800",
    "WRONG_PARENT": "bg-pink-100 text-pink-800",
    "PLANNING": "bg-blue-100 text-blue-800",
    "PLANNED": "bg-slate-200 text-slate-700",
    "APPLYING": "bg-blue-100 text-blue-800",
    "APPLIED": "bg-green-100 text-green-800",
    "ROLLING_BACK": "bg-blue-100 text-blue-800",
    "ROLLED_BACK": "bg-slate-200 text-slate-700",
    "DONE": "bg-green-100 text-green-800",
    "SKIPPED": "bg-slate-200 text-slate-700",
    "MANUAL": "bg-yellow-100 text-yellow-800",
    "ROLLBACK_ERROR": "bg-red-100 text-red-800",
}


def fmt_dt(value) -> str:
    return value.strftime("%Y-%m-%d %H:%M") + " UTC" if value else ""


templates.env.filters["fromjson"] = lambda s: json.loads(s or "null")
templates.env.globals.update(
    status_class=lambda s: STATUS_CLASSES.get(s, "bg-slate-100 text-slate-700"),
    fmt_dt=fmt_dt,
    display_key=display_key,
    format_strategies=format_strategies,
    short_strategy=short_strategy,
    NORMALISATION_LABELS=NORMALISATION_LABELS,
)


def redirect(url: str, msg: str | None = None, err: str | None = None) -> RedirectResponse:
    params = {k: v for k, v in (("msg", msg), ("err", err)) if v}
    if params:
        url += ("&" if "?" in url else "?") + urlencode(params)
    return RedirectResponse(url, status_code=303)


def get_or_404(session, model, obj_id: int):
    obj = session.get(model, obj_id)
    if obj is None:
        raise HTTPException(404, f"{model.__name__} {obj_id} not found")
    return obj
