#!/usr/bin/env python3
"""
reference_to_image.py

Example:
  export OPENAI_API_KEY="..."
  python reference_to_image.py \
    --reference ./reference.jpg \
    --prompt "Turn this into a cinematic watercolor illustration at sunset." \
    --output ./result.png
"""

import argparse
import base64
import mimetypes
import os
from pathlib import Path
from dotenv import load_dotenv

from openai import OpenAI

load_dotenv()

def main():
    parser = argparse.ArgumentParser(
        description="Generate a new image using an input image as visual reference."
    )
    parser.add_argument(
        "--reference",
        required=True,
        type=Path,
        help="Path to the reference image (PNG, JPEG, or WebP).",
    )
    parser.add_argument(
        "--prompt",
        required=True,
        help="Description of the desired new image.",
    )
    parser.add_argument(
        "--output",
        default="generated.png",
        type=Path,
        help="Output file path (default: generated.png).",
    )
    parser.add_argument(
        "--model",
        default="gpt-image-2.5-sunburst",
        choices=["gpt-image-2.5-sunburst", "gpt-image-2.5-flare"],
        help="Sunburst prioritizes detailed/precise work; Flare is faster.",
    )
    parser.add_argument(
        "--quality",
        default="high",
        choices=["low", "medium", "high", "xhigh", "max", "auto"],
    )
    parser.add_argument(
        "--size",
        default="auto",
        help='Output size, e.g. "1024x1024", "1536x1024", or "auto".',
    )
    parser.add_argument(
        "--format",
        dest="output_format",
        default="png",
        choices=["png", "jpeg", "webp"],
        help="Output image format.",
    )
    parser.add_argument(
        "--background",
        default="auto",
        choices=["auto", "opaque", "transparent"],
        help="Use transparent only with PNG or WebP.",
    )
    parser.add_argument(
        "--safety-identifier",
        default=None,
        help="Optional stable, privacy-preserving end-user identifier.",
    )

    args = parser.parse_args()

    if not args.reference.is_file():
        parser.error(f"Reference image not found: {args.reference}")

    if args.background == "transparent" and args.output_format == "jpeg":
        parser.error("Transparent backgrounds require PNG or WebP output.")

    if not os.environ.get("OPENAI_API_KEY"):
        parser.error("Set OPENAI_API_KEY in your environment before running.")

    mime_type, _ = mimetypes.guess_type(args.reference.name)
    if mime_type not in {"image/png", "image/jpeg", "image/webp"}:
        parser.error("Reference must be a PNG, JPEG, or WebP image.")

    client = OpenAI()

    # State explicitly how the reference should be treated; this reduces
    # unintended literal preservation or wholesale alteration.
    full_prompt = f"""Use the supplied image as a visual reference.

Create a new image based on this instruction:
{args.prompt}

Preserve relevant subject identity, composition, objects, or visual traits from
the reference only where they help satisfy the instruction. Produce a complete,
polished standalone image with no annotations, guides, or UI elements.
"""

    with args.reference.open("rb") as reference_file:
        request = {
            "model": args.model,
            "image": (args.reference.name, reference_file, mime_type),
            "prompt": full_prompt,
            "quality": args.quality,
            "size": args.size,
            "output_format": args.output_format,
            "background": args.background,
        }

        if args.safety_identifier:
            request["safety_identifier"] = args.safety_identifier

        result = client.images.edit(**request)

    image_bytes = base64.b64decode(result.data[0].b64_json)

    # Keep suffix consistent with the API output format.
    extension = {"png": ".png", "jpeg": ".jpg", "webp": ".webp"}[
        args.output_format
    ]
    output_path = args.output.with_suffix(extension)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(image_bytes)

    print(f"Saved generated image to: {output_path}")


if __name__ == "__main__":
    main()
