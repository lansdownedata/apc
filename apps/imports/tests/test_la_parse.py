"""Reading and joining the two LimoAnywhere exports (APC-146). Every row is synthetic."""

from decimal import Decimal

import pytest

from apps.imports import la_parse
from apps.imports.la_parse import FileProblem, RowError

from .la_helpers import DROPOFF, b_bytes, b_row, c_bytes, c_row, stray_quote


def _join(c_rows, b_rows):
    c, c_errors = la_parse.read_c(c_bytes(c_rows))
    b, b_errors = la_parse.read_b(b_bytes(b_rows))
    trips, errors = la_parse.join(c, b)
    return trips, c_errors + b_errors + errors


def test_one_trip_joins_with_every_field():
    trips, errors = _join([c_row()], [b_row()])
    assert errors == []
    (trip,) = trips
    assert trip["conf"] == "50001"
    assert trip["row"] == 2
    assert trip["customer"] == "Jordan Example"
    assert trip["customer_key"] == "jordan example"
    assert trip["date"] == "2025-03-14"
    assert trip["time"] == "14:30"
    assert (trip["drop_date"], trip["drop_time"]) == ("2025-03-14", "18:30")
    assert trip["created"] == "2025-03-01T09:15:00"
    assert trip["total"] == "1681.63"
    assert trip["net_pay"] == "1200.00"
    assert trip["paid"] == "1681.63"
    assert trip["payment_status"] == "PAID"
    assert trip["vendor"] == "Example Coach, Inc"
    assert trip["passenger"] == "Pat Rider"
    assert trip["passenger_email"] == "pat.rider@example.com"
    assert trip["booker"] == "Jordan Example"
    assert trip["pax"] == 3
    pickup, dropoff = trip["ends"]
    assert pickup["city"] == "Washington" and pickup["state"] == "DC"
    assert (pickup["lat"], pickup["lng"]) == ("38.897700", "-77.036500")
    assert dropoff["address"] == DROPOFF
    assert dropoff["postal"] == "20004"


def test_money_strips_dollar_signs_and_commas():
    assert la_parse.money("$1,681.63", "Trip Total") == Decimal("1681.63")
    assert la_parse.money("", "Trip Total") == Decimal("0.00")
    with pytest.raises(RowError):
        la_parse.money("abc", "Trip Total")
    with pytest.raises(RowError):
        la_parse.money("-5", "Trip Total")


def test_drop_off_earlier_than_pickup_is_the_next_day():
    trips, _ = _join([c_row(**{"PU Time": "10:00 PM", "DO Time": "01:30 AM"})], [b_row()])
    assert (trips[0]["drop_date"], trips[0]["drop_time"]) == ("2025-03-15", "01:30")


def test_a_blank_drop_off_time_stays_blank():
    trips, _ = _join([c_row(**{"DO Time": ""})], [b_row()])
    assert trips[0]["drop_time"] == "" and trips[0]["drop_date"] == ""


def test_bad_cells_are_row_errors_naming_each_problem():
    trips, errors = _join(
        [c_row(**{"PU Date": "2025-03-14", "Trip Total": "lots"})], [b_row(**{"PU Date": ""})]
    )
    assert trips == []
    assert "PU Date must look like 03/14/2025" in errors[0]["reason"]
    assert "Trip Total isn't an amount" in errors[0]["reason"]


def test_headers_are_order_free_and_case_blind():
    headers = [h.upper() for h in reversed(la_parse.C_COLUMNS)]
    content = c_bytes([{h.upper(): v for h, v in c_row().items()}], headers=headers)
    records, errors = la_parse.read_c(content)
    assert errors == []
    assert records[0]["Conf#"] == "50001"
    assert records[0]["Trip Total"] == "1,681.63"


def test_a_missing_column_refuses_the_file_and_names_it():
    headers = [h for h in la_parse.C_COLUMNS if h not in ("Status", "Affiliate Total Net Pay")]
    with pytest.raises(FileProblem, match="missing these columns: Status, Affiliate Total Net Pay"):
        la_parse.read_c(c_bytes([c_row()], headers=headers))


def test_file_b_reads_the_repeated_columns_pickup_set_first():
    row = b_row(
        **{
            "Pickup Airline Code": "UA",
            "Pickup Airport Code": "IAD",
            "Pickup Flight Number": "919",
            "Drop-Off Airport Code": "DCA",
            "Drop-Off Airline Code": "AA",
            "Drop-Off Flight Number": "1234",
        }
    )
    trips, _ = _join([c_row()], [row])
    pickup, dropoff = trips[0]["ends"]
    assert (pickup["airport"], pickup["airline"], pickup["flight"]) == ("IAD", "UA", "919")
    assert (dropoff["airport"], dropoff["airline"], dropoff["flight"]) == ("DCA", "AA", "1234")


def test_a_stray_quote_in_the_pickup_address_is_mended_in_file_c():
    content = stray_quote(c_bytes([c_row()]), "50001")
    records, errors = la_parse.read_c(content)
    assert errors == []
    record = records[0]
    assert record["Pickup Address"] == "Hangar 5, WV, 25405"
    assert record["Drop-Off Address"] == DROPOFF
    assert record["Status"] == "Done"
    assert record["Affiliate Total Net Pay"] == "1,200.00"


def test_a_stray_quote_in_the_pickup_address_is_mended_in_file_b():
    content = stray_quote(b_bytes([b_row()]), "50001")
    records, errors = la_parse.read_b(content)
    assert errors == []
    record = records[0]
    assert record["Pickup Address"] == "Hangar 5, WV, 25405"
    assert record["Pickup City"] == "Washington"
    assert record["Conf#"] == "50001"
    assert record["Invoice #"] == ""
    assert record["Affiliate Name"] == "Example Coach, Inc"


def test_a_conf_in_one_file_only_is_a_row_error():
    trips, errors = _join(
        [c_row(), c_row(**{"Conf#": "50002"})], [b_row(), b_row(**{"Conf#": "50003"})]
    )
    assert [t["conf"] for t in trips] == ["50001"]
    reasons = sorted(e["reason"] for e in errors)
    assert reasons == [
        "Conf# 50002 isn't in the address report",
        "Conf# 50003 isn't in the trip report",
    ]


def test_a_repeated_conf_is_a_row_error():
    trips, errors = _join([c_row(), c_row()], [b_row()])
    assert trips == []
    assert {e["reason"] for e in errors} == {"Conf# 50001 appears more than once"}


def test_files_that_disagree_on_the_pickup_date_are_a_row_error():
    trips, errors = _join([c_row()], [b_row(**{"PU Date": "03/15/2025"})])
    assert trips == []
    assert errors[0]["reason"] == "The two files disagree on the pickup date"


def test_a_file_over_5_mb_is_refused(monkeypatch):
    monkeypatch.setattr(la_parse, "MAX_BYTES", 100)
    with pytest.raises(FileProblem, match="over 5 MB"):
        la_parse.read_c(c_bytes([c_row()]))


def test_more_than_10000_rows_is_refused(monkeypatch):
    monkeypatch.setattr(la_parse, "MAX_ROWS", 1)
    with pytest.raises(FileProblem, match="has 2 rows"):
        la_parse.read_c(c_bytes([c_row(), c_row(**{"Conf#": "50002"})]))


def test_a_file_that_is_not_text_is_refused():
    with pytest.raises(FileProblem):
        la_parse.read_c(b"\x00\x01\x02")


def test_norm_name_folds_case_dots_and_spaces():
    assert la_parse.norm_name("  Dr.  Pat   O'Rider ") == "dr pat o'rider"
