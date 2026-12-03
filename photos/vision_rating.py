"""
Rates photos on this Mac with Apple's Vision framework.

Replaces the Ollama vision model: there is no server to keep running and no
model to download, and each photo takes well under a second on the Neural
Engine. Nothing leaves the Mac. Three Vision requests are used:

- VNCalculateImageAestheticsScoresRequest (macOS 15+): an overall aesthetics
  score from -1 to 1, and whether the image is a "utility" shot (screenshot,
  receipt, document).
- VNDetectFaceCaptureQualityRequest: each face and how well it was captured
  (focus, lighting, pose, expression), from 0 to 1.
- VNClassifyImageRequest: scene labels such as "child", "baby", "people",
  "screenshot" and "document".

score_analysis() turns those signals into the same rating fields the selector
used with Ollama (score, family_content, print_quality, people_count,
children_present, reasoning).
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Tuple

try:  # HEIC/HEIF support in Pillow, used for EXIF dates and print conversion
    from pillow_heif import register_heif_opener

    register_heif_opener()
    HEIF_SUPPORTED = True
except ImportError:  # pragma: no cover - depends on environment
    HEIF_SUPPORTED = False

try:
    import Foundation
    import objc
    import Quartz
    import Vision
except ImportError:  # pragma: no cover - not macOS, or pyobjc missing
    Vision = None

# Faces smaller than this fraction of the frame are people in the background.
MIN_FACE_AREA = 0.004
# Label confidence needed to count a label as present.
LABEL_THRESHOLD = 0.3
UTILITY_LABELS = ("screenshot", "document", "printed_page", "receipt", "handwriting")
CHILD_LABELS = ("child", "baby")


class VisionError(RuntimeError):
    """Raised when Vision is unavailable or can't analyze an image."""


def check_available() -> None:
    if Vision is None:
        raise VisionError(
            "Apple Vision isn't available. This needs macOS and the pyobjc-framework-Vision package "
            "(re-run ./setup_photo_selector.sh)."
        )
    if not hasattr(Vision, "VNCalculateImageAestheticsScoresRequest"):
        raise VisionError("Photo aesthetics scoring needs macOS 15 (Sequoia) or later.")


@dataclass
class ImageAnalysis:
    aesthetics: float  # -1 (poor) to 1 (excellent)
    is_utility: bool  # Apple's screenshot/document flag
    faces: List[Tuple[float, float]] = field(default_factory=list)  # (area fraction, capture quality 0..1)
    labels: Dict[str, float] = field(default_factory=dict)  # label -> confidence 0..1


def _orientation(url) -> int:
    source = Quartz.CGImageSourceCreateWithURL(url, None)
    if source is None:
        raise VisionError("not a readable image")
    props = Quartz.CGImageSourceCopyPropertiesAtIndex(source, 0, None) or {}
    try:
        return int(props.get(Quartz.kCGImagePropertyOrientation, 1))
    except (TypeError, ValueError):
        return 1


def analyze(path: Path) -> ImageAnalysis:
    """Run the Vision requests on one image file (JPEG, PNG, HEIC, TIFF...)."""
    check_available()
    with objc.autorelease_pool():
        url = Foundation.NSURL.fileURLWithPath_(str(path))
        handler = Vision.VNImageRequestHandler.alloc().initWithURL_orientation_options_(
            url, _orientation(url), None
        )
        aesthetics = Vision.VNCalculateImageAestheticsScoresRequest.alloc().init()
        faces = Vision.VNDetectFaceCaptureQualityRequest.alloc().init()
        classify = Vision.VNClassifyImageRequest.alloc().init()
        ok, error = handler.performRequests_error_([aesthetics, faces, classify], None)
        if not ok:
            raise VisionError(f"Vision could not analyze the image: {error}")

        results = aesthetics.results() or []
        if not results:
            raise VisionError("Vision returned no aesthetics score")
        face_list = []
        for face in faces.results() or []:
            box = face.boundingBox()
            quality = face.faceCaptureQuality()
            face_list.append((
                float(box.size.width * box.size.height),
                float(quality) if quality is not None else 0.5,
            ))
        labels = {
            str(obs.identifier()): float(obs.confidence())
            for obs in classify.results() or []
            if obs.confidence() >= 0.05
        }
        return ImageAnalysis(
            aesthetics=float(results[0].overallScore()),
            is_utility=bool(results[0].isUtility()),
            faces=face_list,
            labels=labels,
        )


def _clamp(value: float, low: float = 1.0, high: float = 10.0) -> float:
    return max(low, min(high, value))


def score_analysis(analysis: ImageAnalysis, family_focus: bool = True) -> Dict:
    """Turn Vision's signals into a rating dict.

    print_quality (1-10) comes from the aesthetics score. family_content (1-10)
    comes from the faces in the foreground and how well they were captured.
    With family_focus the overall score is their average, otherwise it is
    print_quality alone. Screenshots and documents always score 1.

    `score` is rounded for display; `score_exact` keeps the decimals so photos
    with the same rounded score are still ranked.
    """
    labels = analysis.labels
    present = sorted((name for name, conf in labels.items() if conf >= LABEL_THRESHOLD),
                     key=lambda name: -labels[name])
    is_utility = analysis.is_utility or any(labels.get(l, 0) >= LABEL_THRESHOLD for l in UTILITY_LABELS)

    print_quality = _clamp(1 + 9 * (analysis.aesthetics + 1) / 2)
    foreground = [q for area, q in analysis.faces if area >= MIN_FACE_AREA]
    people = len(foreground)
    face_quality = sum(foreground) / people if people else 0.0
    children = any(labels.get(l, 0) >= LABEL_THRESHOLD for l in CHILD_LABELS)

    if is_utility:
        family_content = 1.0
    elif people == 0:
        family_content = 4.0 if labels.get("people", 0) >= 0.5 else 2.0
    else:
        family_content = _clamp(5 + 5 * face_quality)

    if is_utility:
        exact = 1.0
    elif family_focus:
        exact = (family_content + print_quality) / 2
    else:
        exact = print_quality

    parts = [f"aesthetics {analysis.aesthetics:+.2f}"]
    if is_utility:
        parts.append("looks like a screenshot or document")
    if people:
        parts.append(f"{people} face{'s' if people != 1 else ''} (avg capture quality {face_quality:.2f})")
    else:
        parts.append("no clear faces")
    if present:
        parts.append("labels: " + ", ".join(present[:5]))

    return {
        "score": round(exact),
        "score_exact": round(exact, 3),
        "reasoning": "; ".join(parts),
        "family_content": round(family_content),
        "print_quality": round(print_quality),
        "people_count": people,
        "children_present": children,
        "is_utility": is_utility,
        "aesthetics_score": round(analysis.aesthetics, 3),
        "face_qualities": [round(q, 3) for q in foreground],
        "labels": {name: round(labels[name], 2) for name in present[:8]},
    }


def rate_image(path: Path, family_focus: bool = True) -> Dict:
    return score_analysis(analyze(path), family_focus)
