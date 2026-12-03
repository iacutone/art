#!/usr/bin/env python3
"""
Check that Apple Vision can rate photos, and that the NAS photo folders can be
reached (mounting the share the same way the weekly run does).

    python3 test_photo_rating.py               # synthetic test image + NAS check
    python3 test_photo_rating.py ~/photo.jpg   # rate a real photo too
"""

import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw

from photo_sources import PhotoSourceError, SynologyPhotosSource, make_source
from select_and_print_photos import PhotoSelector, load_config
from vision_rating import HEIF_SUPPORTED, VisionError, check_available, rate_image


def create_test_image(path: Path) -> None:
    img = Image.new("RGB", (800, 600), color="lightblue")
    draw = ImageDraw.Draw(img)
    draw.rectangle([100, 100, 700, 500], outline="darkblue", width=6)
    draw.ellipse([300, 180, 500, 380], fill="red")
    img.save(path, format="JPEG")


def show(label: str, rating: dict) -> None:
    print(f"   {label}: {rating['score']}/10 (exact {rating['score_exact']})")
    print(f"   family content {rating['family_content']}, print quality {rating['print_quality']}, "
          f"people {rating['people_count']}, children {rating['children_present']}")
    print(f"   {rating['reasoning']}")


def check_nas(config: dict) -> bool:
    source = make_source(config)
    if not isinstance(source, SynologyPhotosSource):
        print("   (photo source is Amazon Photos; skipping the NAS check)")
        return True
    try:
        if source.nas:
            source.nas.mount()
            print(f"✅ NAS share available at {source.nas.path}")
        ok = True
        for d in source.photo_dirs:
            folder = source.nas.resolve(d) if source.nas else d
            exists = folder.is_dir()
            ok &= exists
            print(f"   {'✅' if exists else '❌'} {folder}")
        return ok
    except PhotoSourceError as e:
        print(f"❌ {e}")
        return False
    finally:
        source.close()


def main() -> int:
    config = load_config()
    family = config["family_photo_focus"]
    print("🤖 Testing Weekly Photo Selector System")
    print("=" * 40)

    try:
        check_available()
    except VisionError as e:
        print(f"❌ {e}")
        return 1
    print("✅ Apple Vision is available")
    print(f"{'✅' if HEIF_SUPPORTED else '⚠️ '} HEIC support: {'yes' if HEIF_SUPPORTED else 'no (pip install pillow-heif)'}")
    print()

    print("🎯 Rating check (same scoring as the weekly run)...")
    with tempfile.TemporaryDirectory() as tmp:
        test_image = Path(tmp) / "test.jpg"
        create_test_image(test_image)
        try:
            show("Synthetic image (no people, expect a low score)", rate_image(test_image, family))
            for arg in sys.argv[1:]:
                path = Path(arg).expanduser()
                rating = rate_image(path, family)
                if family:
                    rating = PhotoSelector(config, test_mode=True).apply_family_adjustments(rating)
                show(path.name, rating)
        except VisionError as e:
            print(f"❌ {e}")
            return 1
    print()

    print("🗄️  NAS check...")
    nas_ok = check_nas(config)
    print()
    print("🎉 All checks passed." if nas_ok else "⚠️  Rating works, but some photo folders couldn't be reached.")
    return 0 if nas_ok else 1


if __name__ == "__main__":
    sys.exit(main())
