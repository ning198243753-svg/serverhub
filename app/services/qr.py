import base64
import io
import logging

import qrcode

logger = logging.getLogger(__name__)

# 生产环境曾出现过「requirements 里没有 Pillow，qrcode 到 make_image 才报
# ModuleNotFoundError，导致所有卡密查询 500」的事故。PNG 渲染失败时退回 SVG：
# 前端都是 <img src="data:...">，SVG 一样能显示，且不依赖任何图像库。
_png_unavailable = False


def _svg_data_url(content: str) -> str:
    import qrcode.image.svg

    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=2,
        image_factory=qrcode.image.svg.SvgPathImage,
    )
    qr.add_data(content)
    qr.make(fit=True)
    buffer = io.BytesIO()
    qr.make_image().save(buffer)
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded}"


def generate_qr_data_url(content: str) -> str:
    """生成 Base64 Data URL，供前端直接渲染。"""
    global _png_unavailable

    if not _png_unavailable:
        try:
            qr = qrcode.QRCode(
                version=None,
                error_correction=qrcode.constants.ERROR_CORRECT_M,
                box_size=8,
                border=2,
            )
            qr.add_data(content)
            qr.make(fit=True)
            image = qr.make_image(fill_color="#0f172a", back_color="#ffffff")

            buffer = io.BytesIO()
            image.save(buffer, format="PNG")
            encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
            return f"data:image/png;base64,{encoded}"
        except ImportError:
            # 只告警一次：每次查询都打一遍会把日志刷满
            _png_unavailable = True
            logger.error(
                "缺少 Pillow（pip install Pillow），二维码改为 SVG 输出；"
                "请同步修复部署依赖"
            )

    return _svg_data_url(content)


def png_bytes_to_data_url(data: bytes) -> str:
    return f"data:image/png;base64,{base64.b64encode(data).decode('ascii')}"
