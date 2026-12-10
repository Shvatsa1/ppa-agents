"""Customer-name normalisation, exclusions and pair scoring (ppa.intake.names)."""
from ppa.intake import names as N


def E(name, values=None):
    return N.Entity(N.normalise(name), [name], values or {2021: 10.0, 2022: 10.0})


def test_normalise_suffixes_ampersand_ms_punctuation():
    assert N.normalise("Nimbus Tech Pvt. Ltd.") == N.normalise("Nimbus Tech Private Limited") == "nimbus tech"
    assert N.normalise("Rao & Sons Traders") == N.normalise("Rao and Sons Traders")
    assert N.normalise("M/s. Kaveri Foods") == N.normalise("Kaveri Foods Ltd") == "kaveri foods"
    assert N.normalise("The Pellucid-Optics Co") == "pellucid optics"
    # group and geography words stay in the key, so these never merge automatically
    assert N.normalise("Kestrel Industries Holdings Ltd") != N.normalise("Kestrel Industries Ltd")
    assert N.normalise("Granite Software India Pvt Ltd") != N.normalise("Granite Software Ltd")


def test_exclusions_never_suggested():
    for a, b in [("Kestrel Industries Ltd", "Kestrel Industries Holdings Ltd"),
                 ("Granite Software India Pvt Ltd", "Granite Software UK Ltd"),
                 ("Granite Software India Pvt Ltd", "Granite Software Pvt Ltd"),
                 ("Orion Group", "Orion")]:
        p = N.score_pair(E(a), E(b))
        assert p.band == "excluded", (a, b, p)


def test_branch_city_is_a_location_of_the_same_customer():
    assert N.location_split("Bluefin Couriers - Pune") == ("Bluefin Couriers", "Pune")
    assert N.location_split("Bluefin Couriers Mumbai") == ("Bluefin Couriers", "Mumbai")
    assert N.location_split("Granite Software UK") is None


def test_typo_with_handover_is_suggested_and_overlap_is_demoted():
    old = {2021: 20.0, 2022: 20.0, 2023: 0.0, 2024: 0.0}
    new = {2023: 20.0, 2024: 20.0}
    assert N.score_pair(E("Lumen Electricals", old), E("Lumen Electricls", new)).band == "suggest"
    both = {2021: 10.0, 2022: 10.0, 2023: 10.0}
    p = N.score_pair(E("Sterling Paints", both), E("Sterling Prints", both))
    assert p.band == "review" and "same years" in " ".join(p.reasons)


def test_handover_needs_similar_level():
    assert N.handover({2021: 100.0, 2022: 100.0}, {2023: 125.0})
    assert not N.handover({2021: 100.0, 2022: 100.0}, {2023: 140.0})
    assert not N.handover({2021: 100.0, 2022: 100.0}, {2024: 100.0})


def test_blocks_compare_first_word_typos():
    pairs = N.candidate_pairs([E("Lumen Electricals", {2021: 20.0}), E("Lumne Electricals", {2022: 20.0}),
                               E("Zorvex Labs")])
    assert any({p.a, p.b} == {"lumen electricals", "lumne electricals"} for p in pairs)


def test_excel_safe_name():
    assert N.excel_safe_name("=HYPERLINK(1)")[0].startswith("’=")
    s, changed = N.excel_safe_name("A*B ?Traders~")
    assert changed and not set("*?~") & set(s)
    assert N.excel_safe_name("  Plain   Name ")[0] == "Plain Name"
    assert len(N.excel_safe_name("x" * 400)[0]) == 250


def test_country_company_forms_are_separate_entities():
    # found by the review: parent and foreign subsidiary must never merge automatically
    for a, b in [("Siemens AG", "Siemens Ltd"), ("Bosch GmbH", "Bosch Limited"), ("Acme Inc", "Acme LLC"),
                 ("Acme SA", "Acme Ltd")]:
        assert N.normalise(a) != N.normalise(b)
        assert N.score_pair(E(a), E(b)).band == "excluded"
    assert N.normalise("Acme Private Equity") != N.normalise("Acme Equity")   # form words only at the end
    assert N.normalise("Acme Inc") == N.normalise("Acme Incorporated")


def test_numeric_names_cannot_be_read_as_numbers():
    assert N.excel_safe_name("0123")[0] != N.excel_safe_name("123")[0]
    assert not N.excel_safe_name("123")[0].isdigit()
