"""Second opinion from a vision model: is this sky actually worth watching?

The colour score can't tell clouds lit from below (火烧云) from a plain clear-sky glow,
since both are mostly warm, saturated sky. Before a video is rendered or a live alert
goes out, a few frames go to Claude, which names what it sees and rates it 0-10.

Without credentials (ANTHROPIC_API_KEY), or when a call fails, the judge returns None
and the pipeline falls back to the colour score alone.
"""

from __future__ import annotations

import base64
import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path

import cv2
import numpy as np

log = logging.getLogger(__name__)

CATEGORIES = {
    "fire_clouds": "火烧云",
    "colorful_clouds": "彩霞",
    "clear_glow": "晴空霞光",
    "cloud_sea": "云海",
    "storm": "风暴云",
    "fog": "雾",
    "rays": "光柱",
    "rainbow": "彩虹",
    "snow": "雪景",
    "smoke": "烟柱",
    "plain": "平淡",
    "obstructed": "画面受阻",
}

# Models that accept server-side refusal fallbacks (beta server-side-fallback-2026-07-01).
FALLBACK_MODELS = {"claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5",
                   "claude-fable-5-2", "claude-fable-5-1"}

IMAGE_WIDTH = 1024      # final judgement
TRIAGE_WIDTH = 768      # the all-day watch: one frame, asked often

SYSTEM = """\
You rate frames from ALERTCalifornia wildfire-watch webcams, at any time of day: around \
sunrise and sunset, and through the day for cameras someone follows. A timelapse is kept, \
and the viewer is pinged, only when the sky or the landscape is worth watching. Judge the \
sky, the weather and the light, not image quality: these cameras are hazy, compressed, \
and carry a burned-in logo and status bar; ignore those.

Categories:
- fire_clouds: a large area of cloud lit vivid red, orange, pink or purple from below (火烧云).
- colorful_clouds: some clouds catch colour, but patchy or muted.
- clear_glow: warm glow along a clear horizon with no lit clouds.
- cloud_sea: a sea of cloud or fog below the camera, seen from above.
- storm: towering, shelf or storm clouds, virga, lightning.
- fog: fog or low cloud drifting through the terrain.
- rays: strong crepuscular or anticrepuscular rays.
- rainbow: a rainbow.
- snow: fresh snow on the terrain, or snow falling.
- smoke: a smoke plume or wildfire smoke.
- plain: nothing notable (grey overcast, plain blue sky, flat midday light, dusk gloom).
- obstructed: the view is blocked (fog or water on the lens, pointing at the ground, \
too dark to see).

Drama, 0-10:
- 0-2: nothing to see.
- 3-4: pleasant but ordinary.
- 5-6: nice; a viewer would glance at it.
- 7-8: dramatic; worth stopping for.
- 9-10: exceptional.
A clear-sky glow without lit clouds is at most 5, however intense the colour. A cloud \
sea, storm, fog, rays, rainbow or snow can score high without warm colour. Ordinary \
daytime scenes (blue sky, scattered fair-weather clouds, haze) are 0-3.

When several frames are given they come from the same camera, minutes apart unless the \
context says they span the whole day; rate the best moment (for a whole day: the day as a \
sped-up timelapse). caption_zh is a short Chinese phrase (at most 12 characters) naming what \
makes it worth seeing, e.g. 「云海之上的火烧云」, or what is missing if nothing is."""

SCHEMA = {
    "type": "object",
    "properties": {
        "category": {"type": "string", "enum": list(CATEGORIES)},
        "drama": {"type": "integer"},
        "caption_zh": {"type": "string"},
    },
    "required": ["category", "drama", "caption_zh"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class Verdict:
    category: str
    drama: int
    caption: str
    model: str

    @property
    def label(self) -> str:
        return CATEGORIES.get(self.category, self.category)

    def to_dict(self) -> dict:
        return {**asdict(self), "label": self.label}


def _encode(img: np.ndarray | Path, width: int = IMAGE_WIDTH) -> str | None:
    if isinstance(img, Path):
        img = cv2.imread(str(img))
    if img is None:
        return None
    h, w = img.shape[:2]
    if w > width:
        img = cv2.resize(img, (width, round(h * width / w)), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
    return base64.standard_b64encode(buf.tobytes()).decode("ascii") if ok else None


class Judge:
    """role "final" rates a finished window before it becomes a video; role "triage" is the
    all-day watch of followed cameras (one smaller frame, asked often; judge.triage_model)."""

    def __init__(self, cfg: dict, role: str = "final"):
        self.cfg = cfg["judge"]
        self.role = role
        if role == "triage":
            self.model = self.cfg.get("triage_model") or self.cfg["model"]
            self.effort = self.cfg.get("triage_effort") or self.cfg["effort"]
            self.width = TRIAGE_WIDTH
        else:
            self.model, self.effort, self.width = self.cfg["model"], self.cfg["effort"], IMAGE_WIDTH
        self.enabled = bool(self.cfg["enabled"])
        self._client = None
        if not self.enabled:
            return
        try:
            import anthropic
        except ImportError:
            log.info("judge off: the anthropic package is not installed")
            self.enabled = False
            return
        self._anthropic = anthropic
        self._client = anthropic.Anthropic(timeout=120.0)

    @property
    def min_drama(self) -> int:
        return int(self.cfg["min_drama"])

    @property
    def gate_score(self) -> float:
        return float(self.cfg["gate_score"])

    def describe(self) -> str:
        return f"{self.model} (min drama {self.min_drama})" if self.enabled else "off"

    def _disable(self, why: str) -> None:
        log.warning("judge off for this run: %s. Falling back to the colour score.", why)
        self.enabled = False

    def judge(self, images: list[np.ndarray | Path], context: str,
              cache: Path | None = None) -> Verdict | None:
        """Rate up to a few frames from one camera. None = no opinion (judge off or failed).
        With `cache`, verdicts for the same frame files are reused instead of paid for twice."""
        if not self.enabled:
            return None
        key = None
        if cache is not None and all(isinstance(i, Path) for i in images):
            key = f"{self.model}|{self.effort}|" + ",".join(p.name for p in images)
            stored = _read_cache(cache).get(key)
            if stored:
                return Verdict(stored["category"], stored["drama"], stored["caption"], stored["model"])
        v = self._call(images, context)
        if v is not None and key is not None:
            data = _read_cache(cache)
            data[key] = asdict(v)
            cache.write_text(json.dumps(data, indent=2, ensure_ascii=False))
        return v

    def _call(self, images: list[np.ndarray | Path], context: str) -> Verdict | None:
        blocks = []
        for img in images:
            data = _encode(img, self.width)
            if data:
                blocks.append({"type": "image",
                               "source": {"type": "base64", "media_type": "image/jpeg", "data": data}})
        if not blocks:
            return None
        blocks.append({"type": "text", "text": context})
        model = self.model
        extra = {}
        if model in FALLBACK_MODELS:
            extra = {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
        a = self._anthropic
        try:
            resp = self._client.beta.messages.create(
                model=model,
                max_tokens=4096,
                system=SYSTEM,
                messages=[{"role": "user", "content": blocks}],
                output_config={"effort": self.effort,
                               "format": {"type": "json_schema", "schema": SCHEMA}},
                **extra,
            )
        except (a.AuthenticationError, a.PermissionDeniedError) as e:
            self._disable(f"API key rejected ({e.status_code})")
            return None
        except a.NotFoundError:
            self._disable(f"model {model!r} not found")
            return None
        except a.BadRequestError as e:
            self._disable(f"request rejected: {e.message}")
            return None
        except a.APIStatusError as e:
            log.warning("judge call failed (%s), using the colour score", e.status_code)
            return None
        except a.APIConnectionError as e:
            log.warning("judge unreachable (%s), using the colour score", e)
            return None
        except TypeError as e:
            # Raised by the SDK before sending when no API key or token is configured.
            if "authentication" in str(e).lower():
                self._disable("no ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN")
                return None
            raise
        if resp.stop_reason != "end_turn":
            log.warning("judge gave no verdict (stop reason %s)", resp.stop_reason)
            return None
        text = next((b.text for b in resp.content if b.type == "text"), "")
        try:
            d = json.loads(text)
            v = Verdict(d["category"], max(0, min(10, int(d["drama"]))),
                        str(d["caption_zh"]).strip()[:24], resp.model)
        except (ValueError, KeyError, TypeError):
            log.warning("judge returned unreadable output: %.200s", text)
            return None
        u = resp.usage
        log.info("judge%s: %s %d/10 「%s」 (%s, %d in / %d out tokens)",
                 "" if self.role == "final" else f" [{self.role}]", v.category, v.drama,
                 v.caption, resp.model, u.input_tokens, u.output_tokens)
        return v


def _read_cache(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def context_line(cam_name: str, when: str, kind: str | None = None,
                 minutes_from_event: float | None = None) -> str:
    rel = ""
    if kind in ("sunrise", "sunset") and minutes_from_event is not None:
        m = round(minutes_from_event)
        rel = f", {abs(m)} min {'after' if m >= 0 else 'before'} {kind}"
    return f"Camera: {cam_name}. Local time {when}{rel}."
