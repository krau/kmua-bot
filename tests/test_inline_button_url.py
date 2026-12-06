"""回归测试：inline query 的 url 按钮不能带无效链接（issue #71）。"""

from __future__ import annotations

import pytest

from kmua.common.utils import is_usable_button_url


@pytest.mark.parametrize(
    "url",
    [
        None,
        "",
        " ",
        "https://t.me/c/-123456789/42",  # 普通群才会产生这种形态
        "https://t.me/c/-1001234567890/42",
        "https://example.com/x/42",
        "https://t.me/acherkrau/",  # 缺 message id
        "https://t.me/",
    ],
)
def test_rejects_unusable(url):
    assert is_usable_button_url(url) is False


@pytest.mark.parametrize(
    "url",
    [
        "https://t.me/c/1234567890/42",  # 超级群
        "https://t.me/acherkrau/42",  # 公开用户名
        "https://t.me/kmua_bot/42",
    ],
)
def test_accepts_usable(url):
    assert is_usable_button_url(url) is True
