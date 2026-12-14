from aiogram.client.session.aiohttp import AiohttpSession


def test_telegram_session_accepts_proxy() -> None:
    session = AiohttpSession(proxy="http://vlooper-egress:3128")

    assert session.proxy == "http://vlooper-egress:3128"
