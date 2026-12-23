"""テスト全体の共通設定。

本番機で pytest を流しても、本物の通知(~/DISK_ALERT.txt への追記・notify-send)が出ないようにする。
alert_notify の出力先と外部コマンドを差し替えるので、`from alert_notify import alert` で取り込んだ側にも効く。
"""
import os
import subprocess
import sys
import types

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

import alert_notify  # noqa: E402  先に取り込み、どのテストもこのモジュールを使うようにする


@pytest.fixture(autouse=True)
def no_real_notifications(tmp_path_factory, monkeypatch):
    monkeypatch.setattr(alert_notify, "ALERT_FILE", str(tmp_path_factory.mktemp("alert") / "DISK_ALERT.txt"))
    monkeypatch.setattr(alert_notify, "subprocess", types.SimpleNamespace(
        run=lambda cmd, **k: subprocess.CompletedProcess(cmd, 0)))
