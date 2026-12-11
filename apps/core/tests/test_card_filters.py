import pytest

from apps.core.templatetags.card_filters import card_badge


@pytest.mark.parametrize(
    "brand,expected",
    [
        ("visa", "VISA"),
        ("mastercard", "MC"),
        ("amex", "AMEX"),
        ("discover", "DISC"),
        ("diners", "DC"),
        ("jcb", "JCB"),
        ("unionpay", "UPAY"),
        ("eftpos_au", "EFT"),
        ("", "CARD"),
        (None, "CARD"),
        ("unknown", "CARD"),
        ("cartes_bancaires", "CB"),
    ],
)
def test_the_badge_label_fits_the_brand_box(brand, expected):
    """The badge is 40px wide: "MASTERCARD" ran out of it on the contact's Cards tab."""
    label = card_badge(brand)
    assert label == expected
    assert len(label) <= 4


def test_an_unlisted_brand_is_cut_to_four_letters():
    assert card_badge("someday_network") == "SOME"
