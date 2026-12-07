import base64
import io
from PIL import Image

MAX_IMAGE_DIM = 1920

def process_input(screenshot_base64: str = None, user_query: str = ""):
    """
    Normalizes and resizes incoming visual context without making a redundant
    pre-pass LLM call, passing the image directly to the reasoning model.
    """
    result = {
        "screen_text": "",
        "screen_summary": "",
        "ui_elements": [],
        "user_query": user_query or "",
        "pil_images": []
    }

    if not screenshot_base64:
        return result

    # Support lists of PIL images passed by /api/query
    if isinstance(screenshot_base64, list):
        result["pil_images"] = screenshot_base64
        return result

    try:
        if "," in screenshot_base64:
            screenshot_base64 = screenshot_base64.split(",", 1)[1]

        img_data = base64.b64decode(screenshot_base64)
        img = Image.open(io.BytesIO(img_data))

        # Downscale oversized 4K/retina screenshots to reduce latency while preserving text clarity
        if max(img.size) > MAX_IMAGE_DIM:
            img.thumbnail((MAX_IMAGE_DIM, MAX_IMAGE_DIM), Image.Resampling.LANCZOS)

        result["screenshot_base64"] = screenshot_base64
        result["pil_images"] = [img]
    except Exception as e:
        print(f"Vision input normalization error: {e}")

    return result
