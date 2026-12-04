"""测试默认离线：禁止 DOI/arXiv 等外部网络请求。

需要验证联网行为的测试可自行 ``monkeypatch.delenv("CHECK_MENTOR_OFFLINE")``。
"""
import pytest


@pytest.fixture(autouse=True)
def _offline_by_default(monkeypatch):
    monkeypatch.setenv("CHECK_MENTOR_OFFLINE", "1")
    # 单元测试不自动调用主页生成（避免真实模型/网络）；需要时单独开启。
    monkeypatch.setenv("CHECK_MENTOR_AUTO_HOMEPAGE", "0")
