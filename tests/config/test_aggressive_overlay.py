"""The operator overlay is the source of the aggressive risk and exit numbers."""

from __future__ import annotations

import os
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from pumpgrok.config.sections.paper import PaperSettings, paper_auto_refusal
from pumpgrok.config.settings import ConfigError, Settings, load_settings

ROOT = Path(__file__).resolve().parents[2]
OVERLAY = ROOT / "src" / "pumpgrok" / "config" / "operators" / "aggressive-paper.toml"


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("PUMPGROK_"):
            monkeypatch.delenv(name, raising=False)


def test_overlay_supplies_risk_exits_and_slippage(
    clean_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PUMPGROK_CONFIG", str(OVERLAY))
    settings = load_settings()
    assert settings.risk.max_trade_fraction == Decimal("0.03")
    assert settings.risk.max_token_fraction == Decimal("0.07")
    assert settings.risk.max_open_positions == 5
    assert settings.risk.max_trades_per_day == 30
    assert settings.risk.drawdown_halt_fraction == Decimal("0.18")
    assert settings.risk.daily_loss_halt_fraction == Decimal("0.05")
    assert settings.exits.stop_loss_pct == 18.0
    assert settings.exits.take_profit_pct == 180.0
    assert settings.exits.trailing_stop_pct == 22.0
    assert settings.exits.max_hold_seconds == 2400.0
    assert settings.exits.stop_loss_poll_seconds == 5.0
    assert settings.paper.max_slippage_bps == 300
    assert settings.paper.auto_approve is False
    assert settings.paper.engagement == "paper"
    assert settings.effective_mode == "paper"
    assert settings.rpc.endpoints == [
        "https://mainnet.helius-rpc.com",
        "https://api.mainnet-beta.solana.com",
    ]
    assert settings.rpc.key_hosts() == ("mainnet.helius-rpc.com",)


def test_auto_approve_refuses_unless_paper(clean_env: None) -> None:
    assert paper_auto_refusal("live", "paper", True) is not None
    assert paper_auto_refusal("paper", "research", True) is not None
    assert paper_auto_refusal("paper", "paper", True) is None
    assert paper_auto_refusal("live", "paper", False) is None
    with pytest.raises(ValidationError):
        Settings(mode="live", paper=PaperSettings(auto_approve=True, engagement="paper"))
    with pytest.raises(ValidationError):
        Settings(mode="paper", paper=PaperSettings(auto_approve=True, engagement="research"))


def test_operator_file_cannot_opt_in_under_live(
    clean_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    overlay = tmp_path / "live-auto.toml"
    overlay.write_text(
        '[execution]\nmode = "paper"\n\n[paper]\nengagement = "paper"\nauto_approve = true\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("PUMPGROK_CONFIG", str(overlay))
    monkeypatch.setenv("PUMPGROK_MODE", "live")
    with pytest.raises(ConfigError, match="value_error"):
        load_settings()
