"""The number check: what a page states as a number, date or code must be in the text it was written from."""
from studio.library import numcheck


def test_one_value_written_in_different_ways_is_the_same_number():
    text = 'Business costs 89 EUR from 1 March 2026 and includes 1,000 GB; three seats; reason code RC-07.'
    page = '# Plans\n\nBusiness: 89.00 EUR, effective 2026-03-01; 1000 GB included; 3 seats; code RC-07.'
    assert numcheck.unsupported(page, [text]) == []
    assert numcheck.unsupported('# P\n\nA fee of 1.000,50 EUR.', ['a fee of 1,000.50 EUR']) == []           # comma or point as the decimal mark


def test_a_number_or_code_the_text_lacks_is_named_once_and_whole():
    page = '# Plans\n\nBusiness costs 79 EUR (code RC-08); 79 EUR is the price.'
    assert numcheck.unsupported(page, ['Business costs 89 EUR, reason code RC-07.']) == ['RC-08', '79']


def test_title_list_numbers_links_and_citations_are_not_statements():
    assert numcheck.unsupported('# P\n\n## Passo 3\n\nVedi passo 3.', ['Vedi il passo.']) == []                   # its own steps, in any language
    page = ('# Price list 2026\n\n1. Open the page.\n2. Then see step 1. `[source: 1b2c3d4e-0000-4000-8000-000000000042]`\n\n'
            '- See [Plans and prices (2025)](plans-and-prices) and [the site](https://example.com/v9).\n')
    assert numcheck.unsupported(page, ['Open the page and read it.']) == []


def test_an_invented_example_is_caught():
    page = '# Overage\n\nOverage is 0.04 EUR per GB. At 2.5 TB on a 2 TB plan, that is 20 EUR.'
    assert numcheck.unsupported(page, ['Overage is charged at 0.04 EUR per GB per month; Business includes 2 TB.']) == ['2.5', '20']


def test_versions_and_names_with_digits_are_codes_read_whole():
    assert numcheck.unsupported('# L\n\nLicensed Apache-2.0, stored in S3-compatible storage.', ['Apache-2.0 licence; any S3 store']) == []


def test_month_names_and_number_words_of_any_language_count():
    assert numcheck.unsupported('# P\n\nIl piano costa 1.000,50 EUR dal 2026-03-01, per 3 giorni.', ['Costa 1000,50 EUR dal 1 marzo 2026, per tre giorni.']) == []
    assert numcheck.unsupported('# P\n\nGültig ab 01.03.2026, 21 Tage.', ['gültig ab 1. März 2026, einundzwanzig Tage']) == []
    assert numcheck.unsupported('# P\n\nValable 21 jours, 10 000 Go.', ['valable vingt et un jours, 10000 Go']) == []
    assert numcheck.unsupported('# P\n\n23 giorni.', ['ventitre giorni']) == []                                     # with or without the accent
    assert numcheck.unsupported('# P\n\nGültig ab 02.03.2026.', ['gültig ab 1. März 2026']) == ['02.03.2026']


def test_grouping_times_fractions_and_other_digits():
    assert numcheck.unsupported("# P\n\nUp to 1'000 users and 1 234 567 files.", ['up to 1000 users and 1,234,567 files']) == []
    assert numcheck.unsupported('# P\n\n10 300 users.', ['10 teams and 300 users']) == []                        # two numbers side by side
    assert numcheck.unsupported('# P\n\nOpen 08:00 to 18:00, or 6 pm.', ['open from 8 am to 6 pm, until 18:00']) == []
    assert numcheck.unsupported('# P\n\nAt 19:30.', ['at 19:00']) == ['19:30']
    assert numcheck.unsupported('# P\n\nA 50% or 0.5 share.', ['a ½ share']) == []
    assert numcheck.unsupported('# P\n\n٣ days.', ['three days']) == []


def test_an_id_in_the_evidence_supports_no_number():
    cited = 'Refunds are paid [source: 5e6d312e-920c-40ff-8729-4d5c2c2698fb] soon.'      # its digit groups read as 5, 920, 40, 8729
    assert numcheck.unsupported('A refund is paid within 5 days.', [cited]) == ['5']
    assert not numcheck.values(cited)
