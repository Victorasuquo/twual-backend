"""The Sheet export URL must force exactly one header row (see sheet_sync.public_csv_url)."""

from app.config import get_settings
from app.sheet_sync import public_csv_url


def test_public_csv_url_forces_one_header_row() -> None:
    url = public_csv_url(get_settings())
    assert "tqx=out:csv" in url and "headers=1" in url and "sheet=Opportunities" in url
