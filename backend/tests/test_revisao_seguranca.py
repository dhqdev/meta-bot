"""Correções da revisão de 18/12/2026: limites que não podem ser furados e dados que não podem se perder."""

import asyncio
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest
from sqlalchemy import select

from app.core.bars import Bars
from app.db import session_scope
from app.models import Signal, Terminal, Trade
from app.runtime import get_config, update_config
from app.security import box
from tests import fake_mt5
from tests.test_agents import SYMBOL, activate_plan, make_profile, new_signal, running  # noqa: F401
from tests.test_mt5_live_flow import MAGIC, live_office  # noqa: F401


# ------------------------------------------------------ ordem stop × limites da Rita
def test_stop_order_rechecks_limits_when_triggered(office, running):  # noqa: F811
    """Armada com espaço livre; quando dispara, outra entrada já ocupou a vaga: não entra."""

    async def run():
        update_config({"max_open_positions": 1})
        pid = make_profile()
        activate_plan(office, pid)
        stop_sig = await new_signal(office, pid, entry_type="stop")
        assert await office.submit_signal(stop_sig) is None  # armada (a Rita aprovou com 0 posições)
        assert await office.submit_signal(await new_signal(office, pid)) is not None  # a mercado ocupa a vaga
        cashier = office.agent("cashier")
        cashier._pending[stop_sig]["trigger"] = 1.0  # qualquer preço toca o gatilho
        await cashier.process_pending()
        with session_scope() as s:
            sig = s.get(Signal, stop_sig)
            assert sig.status == "cancelado" and "posições abertas" in sig.reason
            assert s.scalar(select(Trade).where(Trade.signal_id == stop_sig)) is None
            assert len(list(s.scalars(select(Trade).where(Trade.status == "open")))) == 1

    asyncio.run(run())


def test_stop_order_never_fires_with_kill_switch(office, running):  # noqa: F811
    async def run():
        pid = make_profile()
        activate_plan(office, pid)
        stop_sig = await new_signal(office, pid, entry_type="stop")
        await office.submit_signal(stop_sig)
        risk = office.agent("risk")
        st = risk.state_kv()
        st.update(kill_switch=True, kill_reason="teste")
        risk.save_state(st)
        cashier = office.agent("cashier")
        cashier._pending[stop_sig]["trigger"] = 1.0
        await cashier.process_pending()
        with session_scope() as s:
            assert s.get(Signal, stop_sig).status == "cancelado"
            assert s.scalar(select(Trade.id)) is None

    asyncio.run(run())


def test_kill_switch_cancels_armed_stop_orders(office, running):  # noqa: F811
    async def run():
        pid = make_profile()
        activate_plan(office, pid)
        stop_sig = await new_signal(office, pid, entry_type="stop")
        await office.submit_signal(stop_sig)
        cashier = office.agent("cashier")
        assert stop_sig in cashier._pending
        risk = office.agent("risk")
        await risk.guard()  # pico registrado
        st = risk.state_kv()
        st["peak_paper"] = 1_000_000.0  # queda enorme desde o pico
        risk.save_state(st)
        await risk.guard()
        assert risk.state_kv()["kill_switch"] is True
        assert stop_sig not in cashier._pending
        with session_scope() as s:
            assert s.get(Signal, stop_sig).status == "cancelado"

    asyncio.run(run())


# -------------------------------------------------------- estado da Rita
def test_guard_keeps_adaptive_risk_changed_while_it_waited(office, running):  # noqa: F811
    """Uma operação fecha (e reduz o risco adaptativo) enquanto a Rita espera a corretora: a redução fica."""

    async def run():
        risk = office.agent("risk")
        await risk.guard()
        real_account = office.paper.account

        async def slow_account():
            acc = await real_account()
            st = risk.state_kv()
            st.update(adaptive_mult=0.5, consec_losses=3)  # o que on_trade_closed gravaria nesse meio tempo
            risk.save_state(st)
            return acc

        office.paper.account = slow_account
        await risk.guard()
        st = risk.state_kv()
        assert st["adaptive_mult"] == 0.5 and st["consec_losses"] == 3

    asyncio.run(run())


def test_switching_mode_does_not_reset_a_blocked_day(office, running):  # noqa: F811
    """Limite do dia batido: ir ao outro modo e voltar não libera a equipe no mesmo dia."""

    async def run():
        risk = office.agent("risk")
        await risk.guard()
        st = risk.state_kv()
        st.update(day_blocked=True, day_stop="loss", day_stop_pnl=-300.0)
        risk.save_state(st)
        key = st["day_key"]
        assert risk.day_stopped() == "loss"

        # outro modo: dia próprio, ainda livre
        st = risk.state_kv()
        risk._switch_day(st, "live:" + key.split(":", 1)[1], key.split(":", 1)[1], 9_000.0)
        assert st["day_blocked"] is False and st["day_start_equity"] == 9_000.0
        risk.save_state(st)
        # volta ao modo do limite batido: continua parado
        await risk.guard()
        st = risk.state_kv()
        assert st["day_key"] == key and st["day_blocked"] is True and st["day_stop"] == "loss"
        assert risk.day_stopped() == "loss"

    asyncio.run(run())


# ------------------------------------------------------- saída por tempo em candles
def _daily_bars(times: list[int]) -> Bars:
    df = pd.DataFrame({"time": times, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0})
    return Bars(df, SYMBOL, "D1", 0.01)


def test_time_exit_counts_candles_not_calendar_days(office):
    cashier = office.agent("cashier")
    day = 86400
    now = datetime(2026, 12, 18, 21, 0, tzinfo=timezone.utc)  # sexta
    entry = now - timedelta(days=9, hours=20)  # entrou na quarta 09/12, quase 10 dias corridos atrás
    # candles diários fechados, só nos pregões (sem sábado e domingo), desde o da entrada
    start = int(entry.replace(hour=0).timestamp())
    times = [
        t for t in (start + i * day for i in range(10))
        if datetime.fromtimestamp(t, tz=timezone.utc).weekday() < 5 and t + day <= now.timestamp()
    ]
    bars = _daily_bars(times)

    async def fake_rates(*args, **kwargs):
        return bars

    office.market.rates = fake_rates
    tr = Trade(symbol=SYMBOL, timeframe="D1", entry_time=entry, direction="buy", volume=0.1, entry_price=1.0, mode="paper")

    async def run():
        # 7 pregões fechados; no relógio já passaram 9 dias (antes saía com max_bars=8 ou 9). Em candles, ainda não.
        assert len(times) == 7
        assert await cashier._time_is_up(tr, 9, now) is False
        assert await cashier._time_is_up(tr, 8, now) is False
        assert await cashier._time_is_up(tr, 7, now) is True

    asyncio.run(run())


# ------------------------------------------------------- posição sem registro (conta real)
def test_orphan_live_position_is_adopted(live_office):  # noqa: F811
    """A ordem foi executada na corretora, mas a resposta se perdeu: o Caio passa a acompanhar a posição."""
    cashier = live_office.agent("cashier")

    async def run():
        # posição da equipe (mesmo número mágico) que não está no banco
        ticket = 555
        fake_mt5.state.positions[ticket] = fake_mt5.Position(ticket, "EURUSD", 0, 0.1, 1.1000, 1.0980, 1.1040, MAGIC, 0.0, "MB teste")
        # e uma posição manual do dono (outro número mágico): nunca é adotada
        fake_mt5.state.positions[556] = fake_mt5.Position(556, "EURUSD", 1, 0.2, 1.1000, 0.0, 0.0, 0, 0.0, "manual")
        await cashier.reconcile_live()  # primeira vez: só anota (a ordem pode estar sendo gravada agora)
        with session_scope() as s:
            assert s.scalar(select(Trade.id)) is None
        await cashier.reconcile_live()
        with session_scope() as s:
            rows = list(s.scalars(select(Trade)))
            assert len(rows) == 1
            tr = rows[0]
            assert tr.ticket == "555" and tr.mode == "live" and tr.status == "open" and tr.direction == "buy"
            assert tr.sl == pytest.approx(1.0980) and tr.initial_sl == pytest.approx(1.0980) and tr.risk_money > 0
        await cashier.reconcile_live()  # já registrada: não duplica
        with session_scope() as s:
            assert len(list(s.scalars(select(Trade)))) == 1

    asyncio.run(run())


def test_orphan_check_waits_while_an_order_is_on_the_way(live_office):  # noqa: F811
    cashier = live_office.agent("cashier")

    async def run():
        fake_mt5.state.positions[777] = fake_mt5.Position(777, "EURUSD", 0, 0.1, 1.1000, 1.0980, 1.1040, MAGIC, 0.0, "MB teste")
        cashier._opening = 1
        await cashier.reconcile_live()
        await cashier.reconcile_live()
        with session_scope() as s:
            assert s.scalar(select(Trade.id)) is None
        cashier._opening = 0

    asyncio.run(run())


# --------------------------------------------------------------- API
def test_terminal_test_never_sends_stored_token_elsewhere(client_owner):
    with session_scope() as s:
        row = Terminal(name="MT5", bridge_url="http://100.64.0.10:8001", token_enc=box().encrypt("token-secreto-do-bridge"), active=True)
        s.add(row)
        s.flush()
        tid = row.id
    r = client_owner.post("/api/settings/terminals/test", json={"bridge_url": "https://atacante.example", "terminal_id": tid})
    assert r.status_code == 400 and "cadastrado" in r.json()["detail"]


def test_password_confirmation_is_rate_limited(client_owner):
    for _ in range(6):
        r = client_owner.post("/api/system/kill-switch/reset", json={"password": "chute-errado-1"})
        assert r.status_code == 403
    r = client_owner.post("/api/system/kill-switch/reset", json={"password": "SenhaForte123"})
    assert r.status_code == 429


def test_settings_cannot_rewind_config_version(client_owner):
    r = client_owner.put("/api/settings", json={"config_version": 1})
    assert r.status_code == 200
    assert get_config().config_version == 5
