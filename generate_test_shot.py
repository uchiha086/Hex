"""Generate a synthetic 1920x1080 ARAM 3-card augment selection screenshot for testing."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


def _load_cjk_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\simsun.ttc",
    ]
    for path in candidates:
        if Path(path).exists():
            return ImageFont.truetype(path, size=size)
    return ImageFont.load_default()


def create_mock_screenshot(
    output_path: str | Path,
    cards: list[tuple[str, str, str]] | None = None,
) -> Path:
    """Create a 1920x1080 dark-gold mock screen with 3 centered augment cards."""
    if cards is None:
        cards = [
            ("回归基本功", "棱彩强化", "基础技能伤害与治疗提升"),
            ("面包和奶酪", "黄金强化", "E技能获得大量技能急速"),
            ("重量级打击手", "白银强化", "额外生命值转化为攻击力"),
        ]

    width, height = 1920, 1080
    img = Image.new("RGB", (width, height), (14, 20, 32))
    draw = ImageDraw.Draw(img)

    title_font = _load_cjk_font(38)
    card_title_font = _load_cjk_font(34)
    sub_font = _load_cjk_font(22)

    draw.text((760, 110), "选择一个海克斯强化", fill=(235, 205, 130), font=title_font)

    ratios = [
        (0.16, 0.22, 0.37, 0.78),
        (0.395, 0.22, 0.605, 0.78),
        (0.63, 0.22, 0.84, 0.78),
    ]
    border_colors = [(195, 110, 235), (225, 180, 70), (165, 185, 205)]

    for idx, ((x1r, y1r, x2r, y2r), (name, rarity, desc)) in enumerate(zip(ratios, cards)):
        x1, y1, x2, y2 = int(width * x1r), int(height * y1r), int(width * x2r), int(height * y2r)
        draw.rectangle([x1, y1, x2, y2], fill=(24, 34, 54), outline=border_colors[idx % 3], width=4)
        cx = (x1 + x2) // 2
        draw.ellipse([cx - 56, y1 + 55, cx + 56, y1 + 167], fill=(38, 52, 80), outline=border_colors[idx % 3], width=3)
        draw.text((x1 + 36, y1 + 215), name, fill=(245, 245, 245), font=card_title_font)
        draw.text((x1 + 36, y1 + 275), rarity, fill=border_colors[idx % 3], font=sub_font)
        draw.text((x1 + 36, y1 + 335), desc, fill=(185, 195, 215), font=sub_font)

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out)
    return out


if __name__ == "__main__":
    path = create_mock_screenshot(Path(__file__).resolve().parent / "test_cards.png")
    print(f"Generated mock screenshot: {path}")
