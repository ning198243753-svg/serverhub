"""接口时间字段类型：数据库存 UTC，输出转成业务时区（带偏移）。"""

from datetime import datetime
from typing import Annotated

from pydantic import PlainSerializer

from app.core.timeutil import to_local_iso

# 用在响应模型里：JSON 输出为 "2026-10-26T15:20:01+08:00"
LocalDatetime = Annotated[
    datetime,
    PlainSerializer(to_local_iso, return_type=str | None, when_used="json"),
]
