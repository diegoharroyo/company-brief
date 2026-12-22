"""The checks that decide which facts survive. Run: uv run python tests/test_verify.py"""
import sys
from decimal import Decimal

import httpx
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
import brief  # noqa: E402
from brief import Answer, Claim, about_url, relevant, wording_fit, extract, strip, items_fit, norm, numbers, numbers_fit, sentences, support, transient, verify  # noqa: E402

U = "https://example.com"
SENTS = {
    "H1": ("We make wool sneakers for everyday wear.", U),
    "H2": ("Over 200 million pairs donated since 2014.", U),
    "A1": ("Founded in Toronto, Canada.", U + "/about"),
    "A2": ("In 2012, I was a complete shell of the man I am today.", U + "/about"),
    "A3": ("Jane Doe, Founder", U + "/about"),
}


def check(text, sources):
    kept, dropped = verify(Answer(notable=[Claim(text=text, sources=sources)]), SENTS, "Acme")
    return (kept["notable"][0], None) if kept["notable"] else (None, dropped[0]["reason"])


def test_kept_fact_gets_verbatim_quotes_with_urls():
    fact, _ = check("Acme makes wool sneakers and was founded in Toronto.", ["H1", "A1"])
    assert [(q.text, q.url) for q in fact.quotes] == [SENTS["H1"], SENTS["A1"]]
    fact, _ = check("Acme makes wool sneakers for everyday wear.", ["H1", "A1", "H1"])
    assert [q.text for q in fact.quotes] == [SENTS["H1"][0]]  # a cited sentence with no word of the fact is left out



def test_unknown_or_missing_citation_is_dropped():
    assert check("Acme makes wool sneakers.", ["H9"])[1].startswith("cites")
    assert check("Acme makes wool sneakers.", [])[1].startswith("cites")


def test_too_many_citations_is_dropped():
    brief.CFG["max_sources"], old = 2, brief.CFG["max_sources"]
    try:
        assert check("Acme makes wool sneakers.", ["H1", "H2", "A1"])[1].startswith("cites")
    finally:
        brief.CFG["max_sources"] = old


def test_duplicate_ids_count_once():
    fact, _ = check("Acme makes wool sneakers.", ["H1", "H1"])
    assert len(fact.quotes) == 1


def test_number_from_outside_knowledge_is_dropped():
    assert check("Acme donated 200 million pairs since 2012.", ["H2"])[1] == "number not backed by the cited text"
    assert check("Acme donated over 200 million pairs since 2014.", ["H2"])[0]


def test_number_borrowed_from_an_unrelated_cited_sentence_is_dropped():
    # every word and number is somewhere in the cited text, but 2012 is from a sentence about something else
    assert check("Acme was founded in 2012 by Jane Doe.", ["A2", "A3"])[1] == "number not backed by the cited text"
    assert check("Acme donated 200 million pairs since 2014.", ["H1", "H2"])[0]


def test_fact_pinned_on_wrong_sentence_is_dropped():
    assert check("Acme was founded in Toronto, Canada.", ["H1"])[1] == "cites no sentence that shares a word with it"


def test_support_ignores_stopwords_company_name_and_word_endings():
    assert support("Acme launched wool sneakers", "We launch wool sneakers", "Acme") == 1.0
    assert support("Acme sells to agencies", "Built for agency work", "Acme") == 1.0
    assert support("Acme serves 350,000 teams", "Where 350,000+ teams ship", "Acme") == 1.0
    assert numbers_fit("Acme integrates with over 100 tools.", ["100+ integrations"], "Acme")
    assert support("Airtable has 10 million active users", "10M active users", "Airtable") == 1.0
    assert support("Acme sells pizza", "We make wool sneakers", "Acme") == 0.0


def test_support_does_not_match_different_words_with_the_same_start():
    assert support("Acme sells to consumers", "Acme offers consulting", "Acme") == 0.0
    assert support("Acme offers internet service", "An international service firm", "Acme") < 0.6


def test_company_name_only_skipped_as_a_whole():
    assert support("The Wool Company sells wool sneakers", "We make cotton sneakers", "The Wool Company") == 0.5


def test_numbers():
    D = Decimal
    assert numbers("Over 1,000 stores and 4.5 stars in 2024") == {D(1000), D("4.5"), D(2024)}
    assert numbers("1000 stores") == numbers("1,000 stores")
    assert numbers("$400M in revenue") == numbers("US$ 400 million") == numbers("0.4 billion") == {D(400_000_000)}
    assert numbers("$5 billion") != numbers("$5 million")
    assert numbers("₹2 crore") == numbers("20 million") and numbers("50k users") == numbers("50,000 users")
    assert numbers("5 members") == {D(5)}
    assert numbers("1,50,000 businesses") == {D(150000)}  # Indian grouping
    assert not numbers_fit("Acme raised $5 billion.", ["Acme raised $5 million in funding."], "Acme")
    assert numbers_fit("1Password protects 150,000 businesses.", ["Trusted by 150,000+ businesses"], "1Password")


def test_claim_sources_are_normalised():
    assert Claim(text="x", sources=" h1").sources == ["H1"]
    assert Claim(text="x", sources="h1, H2").sources == ["H1", "H2"]
    assert Claim(text="x", sources=3).sources == ["3"] and Claim(text="x", sources=[None, "h2"]).sources == ["H2"]
    assert Answer.model_validate({"sells": None}).sells == []


def test_about_url():
    base = "https://acme.com/"
    assert about_url('<a href="/faq">Questions about orders</a><a href="/about-us">Our Story</a>', base).endswith("/about-us")
    assert about_url('<a href="/permissions">Permissions</a>', base) is None
    assert about_url('<a href=/company#about>Who we are</a>', base) == "https://acme.com/company"
    assert about_url('<a href="https://ACME.com/about">About</a><a href="mailto:a@acme.com">about</a>', base).endswith("/about")
    assert about_url('<a href="/blog/all-about-payroll-taxes">All about payroll</a><a href="/company">About us</a>', base).endswith("/company")
    assert about_url('<a href="/products/mission-control">Mission Control</a>', base) is None
    assert about_url('<a data-href="/about" href="/pricing">Pricing</a>', base) is None
    assert about_url('<a href="/aboutface-collection">New in</a>', base) is None


def test_only_passing_errors_are_retried():
    class E(Exception):
        def __init__(self, status):
            self.status_code = status
    assert transient(TimeoutError()) and transient(E(429)) and transient(E(503))
    assert transient(E(408)) and transient(httpx.ConnectTimeout("x"))
    assert not transient(E(401)) and not transient(E(404)) and not transient(KeyError("GEMINI_API_KEY"))
    assert not transient(ValueError("bad"))


def test_sentences_split_dedupe_and_drop_junk():
    text = ("We make shoes. Since 2015!\n- Regular Price: $56\n- Regular Price: $56\nAccept all cookies\n"
            "home.banner.cta\nGet 20% off your first order\nFree shipping on orders over $50")
    assert sentences(text) == ["We make shoes.", "Since 2015!", "Regular Price: $56"]
    assert sentences("We bake fresh cookies every morning.") == ["We bake fresh cookies every morning."]
    assert sentences("1400+\nCustomers\n6 Million+\nUsers\nIn 2012 we started.") == [
        "1400+ Customers", "6 Million+ Users", "In 2012 we started."]
    assert sentences("Customers\n1400+\nCountries\n50+") == ["Customers 1400+", "Countries 50+"]
    assert sentences("Our impact\n1400+\nCustomers\n50+\nCountries") == ["1400+", "50+"]  # labels alone are menu-sized
    assert sentences("Customers\n1400+\nCountries\n50+\nOur story") == ["1400+", "50+"]
    assert sentences("Meetings booked with Calendly\n1.3B+\nCountries with monthly active users\n240+\nThanks.") == [
        "Meetings booked with Calendly 1.3B+", "Countries with monthly active users 240+", "Thanks."]
    assert numbers_fit("Kissflow serves over 1,200 enterprise customers.", ["Customers 1200+"], "Kissflow")
    assert sentences("2019\nWe opened our first office in Pune.") == ["2019", "We opened our first office in Pune."]
    assert sentences("4.8\nTrusted by 10,000 teams") == ["Trusted by 10,000 teams"]
    assert relevant("boAt sells audio products.", "Their love and support inspires us.", "boAt") is False
    assert relevant("Gymshark was founded in 2012.", "Our legacy began in a garage.", "Gymshark")
    assert sentences("Shirts\nT-Shirts\nTravel essentials\n4.8 ✍️ Engraving Available\n4.5M happy customers\nWe ship.") == [
        "4.5M happy customers", "We ship."]  # menus and product cards go, short real sentences stay
    assert sentences("- Cut costs\n-20% churn\nRead our privacy policy for details.\nPrivacy Policy") == [
        "-20% churn", "Read our privacy policy for details."]
    assert sentences("Built on Node.js\nNode.js\nmonday.com\nnav.menu.home") == ["Built on Node.js"]
    assert sentences("Led by Dr. Rao and J. Smith since 2010. We grew.") == ["Led by Dr. Rao and J. Smith since 2010.", "We grew."]
    assert sentences("3500+ real\ndevices and browsers\n21 global\ndata centers\nWe test apps.\nmore") == [
        "3500+ real devices and browsers", "21 global data centers", "We test apps."]
    assert sentences("Users\n50M+\nCountries\n240+\nUsers\n50M+\nCountries\n240+\nOur leaders") == [
        "Users 50M+", "Countries 240+"]
    assert sentences("Named Leader in\nMagic Quadrant for HCM\nOur story") == ["Named Leader in Magic Quadrant for HCM"]


def test_every_list_item_needs_a_word_in_the_cited_text():
    page = "Brex offers corporate cards, banking and spend management software."
    assert not items_fit("Brex offers cards, treasury investment services, and software.", page, "Brex")
    assert items_fit("Brex offers corporate cards, banking, and spend software.", page, "Brex")
    assert items_fit("BrowserStack serves more than 50,000 customers in 135+ countries.",
                     "Trusted by more than 50,000 customers across 135+ countries", "BrowserStack")
    assert norm("HubSpot CRM™ Platform").split() == ["hubspot", "crm", "platform"]


def test_number_needs_its_neighbouring_word_in_the_same_sentence():
    mit = ["After graduating from MIT in 2014, Alex Bouaziz and Shuo Wang noticed a trend."]
    assert not numbers_fit("Deel was founded in 2014 by MIT graduates Alex Bouaziz and Shuo Wang.", mit, "Deel")
    assert numbers_fit("Alex Bouaziz graduated from MIT in 2014.", mit, "Deel")
    gusto = ["500,000+ businesses", "Launched in 2012 as ZenPayroll, Gusto serves more than 500,000 businesses."]
    assert numbers_fit("Gusto serves more than 500,000 businesses nationwide.", gusto, "Gusto")
    assert numbers_fit("Gusto was launched in 2012 as ZenPayroll.", gusto, "Gusto")
    assert numbers_fit("In 2012, Gusto launched as ZenPayroll.", gusto, "Gusto")
    lsq = ["Trusted by 1600+ organizations worldwide", "250,000 Users"]
    assert numbers_fit("LeadSquared is trusted by over 1,600 organizations and 250,000 users.", lsq, "LeadSquared")
    assert not numbers_fit("LeadSquared has 250,000 customers.", ["250,000 Users", "Our customers love us"], "LeadSquared")
    deel = ["Trusted by 40,000+ companies", "2,000+ local experts combined with in-house compliance logic."]
    assert numbers_fit("Deel has grown to include 2,000+ local experts.", deel, "Deel")
    assert numbers_fit("Deel has grown to include 2000+ local experts.", deel, "Deel")


def test_number_keeps_the_page_hedge():
    assert not numbers_fit("Acme cuts costs by 44%.", ["Cut costs by up to 44%"], "Acme")
    assert numbers_fit("Acme cuts costs by up to 44%.", ["Cut costs by up to 44%"], "Acme")
    assert not numbers_fit("Acme serves over 100,000 teams.", ["100,000 teams and counting"], "Acme")
    assert numbers_fit("Acme serves 100,000 teams.", ["100,000+ teams and counting"], "Acme")
    assert not numbers_fit("Acme has nearly 50 stores.", ["50 stores across India"], "Acme")


def test_same_sentences_twice_in_a_section_is_dropped():
    kept, dropped = verify(Answer(sells=[Claim(text="Acme makes wool sneakers.", sources=["H1"]),
                                         Claim(text="Acme makes sneakers from wool.", sources=["H1"])],
                                  notable=[Claim(text="Acme makes sneakers from wool.", sources=["H1"])]), SENTS, "Acme")
    assert len(kept["sells"]) == 1 and len(kept["notable"]) == 1
    assert dropped[0]["reason"] == "same sentences as an earlier fact in this section"


def test_testimonials_fine_print_and_menus_are_cut():
    assert sentences('"They had us running in 2 weeks." We sell rugs.\nThe card is issued by Sutton Bank.') == ["We sell rugs."]
    assert sentences("By continuing, you agree to our terms.\nWe ship to 40 countries.") == ["We ship to 40 countries."]
    html = """<html><body><nav><a href="/">Shop</a> Service Management Incident Response</nav><main><h1>Acme</h1>
    <p>Acme makes washable rugs for homes with pets and kids, sold online across the US and Canada.</p>
    <div class="testimonial-card"><p>Best rug ever, our dog loves it and it survived three puppies already.</p></div>
    <blockquote>Acme is the future of home goods, said a famous magazine editor last year.</blockquote></main>
    <div id="onetrust-banner"><p>We use cookies to improve your experience on our website today.</p></div>
    <footer><p>Copyright Acme Inc. All rights reserved. Terms of service apply to everything.</p></footer></body></html>"""
    text = extract(html, "https://acme.com/")
    assert "washable rugs" in text
    assert not any(w in text for w in ("Incident", "dog", "future", "cookies", "Copyright"))
    assert "washable" in strip('<div class="menu-open"><main><h1>A</h1><p>washable</p></main></div>')


def test_about_page_on_company_path():
    assert about_url('<a href="/company">Company</a><a href="/company/careers">Careers</a>', "https://acme.com/") == "https://acme.com/company"
    assert about_url('<a href="/pages/about-us">Our Story</a>', "https://acme.com/") == "https://acme.com/pages/about-us"



def test_number_is_checked_where_it_appears():
    assert not numbers_fit("Acme was founded in 2014.", ["Founded in 2010, Acme launched its app in 2014."], "Acme")
    assert not numbers_fit("Acme serves 50,000 enterprises.", ["Used by 500 enterprises and 50,000 users."], "Acme")
    assert numbers_fit("Acme has 50,000 users.", ["Used by 500 enterprises and 50,000 users."], "Acme")
    assert not numbers_fit("Acme grew 40% last year.", ["Acme grew to 40 stores last year."], "Acme")
    assert not numbers_fit("Acme raised $5 million.", ["Acme raised €5 million."], "Acme")
    assert numbers_fit("Acme raised $5 million.", ["Acme raised $5M from investors."], "Acme")
    assert numbers("B2B and Q3 sales") == set()


def test_wording_the_word_count_misses():
    assert wording_fit("Acme does not ship abroad.", "Acme ships abroad.", "Acme") == "a negation not in the cited text"
    assert wording_fit("Acme has no stores.", "Acme has no stores, only online.", "Acme") is None
    assert wording_fit("Liquid Death uses infinitely recyclable cans.",
                       "But make no mistake, our infinitely recyclable cans will murder your thirst.", "Liquid Death") is None
    assert wording_fit("Acme has five offices.", "Acme has three offices.", "Acme") == "number not backed by the cited text"
    assert wording_fit("Acme was the 1st to sell 10x faster.", "Acme was first to sell faster.", "Acme") == "number not backed by the cited text"
    assert wording_fit("Acme sells rugs in Italy.", "Acme sells rugs in the US.", "Acme") == "a name not in the cited text"
    assert wording_fit("Acme Rugs sells rugs in the US.", "We sell rugs in the US.", "Acme Rugs") is None
    assert not items_fit("Acme sells rugs and yoga mats.", "Acme sells rugs.", "Acme")
    # a negation dropped or moved is as wrong as one added
    assert wording_fit("Acme ships to the US.", "We do not ship to the US.", "Acme") == "drops a negation in the cited text"
    assert wording_fit("Acme tests on animals.", "We never test on animals.", "Acme") == "drops a negation in the cited text"
    assert wording_fit("Acme was not founded in Italy.", "Founded in Italy, not France.", "Acme") == "a negation not in the cited text"
    assert wording_fit("Acme does not test on animals.", "We never test on animals.", "Acme") is None
    assert wording_fit("Acme ships to the US.", "No parabens, ever. We ship to the US.", "Acme") is None
    assert wording_fit("Acme sells shoes and socks.", "Not just shoes, but socks too.", "Acme") is None
    assert wording_fit("Acme created a women's shoe.", "And no one expected them to create a shoe, let alone a women's shoe.", "Acme") is None
    # magnitudes in words and superlatives must be on the page
    assert wording_fit("Acme has a million users.", "We have a thousand users.", "Acme") == "number not backed by the cited text"
    assert wording_fit("Acme has 5 million users.", "We have 5M users.", "Acme") is None
    assert wording_fit("Acme is the largest retailer in India.", "We are a retailer in India.", "Acme") == "a superlative not in the cited text"
    assert wording_fit("Acme is the only retailer in India.", "We are the only retailer in India.", "Acme") is None


def test_bad_links_and_exact_about_label():
    assert about_url('<a href="http://[object">x</a><a href="/hello">About us</a>', "https://acme.com/") == "https://acme.com/hello"
    assert about_url('<a href="/a">More about our planet</a><a href="/b">About</a>', "https://acme.com/") == "https://acme.com/b"


def test_abbreviations_and_short_plurals():
    assert sentences("We're FSA/HSA Eligible We're FSA/HSA Eligible") == ["We're FSA/HSA Eligible"]
    assert sentences("Made by Acme Co. in Pune. We ship.") == ["Made by Acme Co. in Pune.", "We ship."]
    assert support("Acme sells apps.", "Acme sells an app.", "Acme") == 1
    assert sentences("Made safe for our beauty products.Acme Sale is live.") == ["Made safe for our beauty products.", "Acme Sale is live."]


def test_true_numbers_from_the_demo_run_are_kept():
    # each was dropped by an earlier, stricter version of the check
    assert numbers_fit("Bombas opened its first retail stores in 2026.",
                       ["In 2026, we opened our first retail stores across the country."], "Bombas")
    assert numbers_fit("Gymshark was founded in 2012 in a garage.",
                       ["Our legacy began in 2012, from a garage in Birmingham, UK."], "Gymshark")
    assert numbers_fit("Plum began its journey in 2013.", ["When we began in 2013, we set out to make good products."], "Plum")
    assert numbers_fit("Minimalist shampoo prices reflect a reduced tax from 18% to 5%.",
                       ["The 56th GST Council has reduced the tax on Haircare (HSN-3305) from 18% to 5%."], "Minimalist")
    assert numbers_fit("Acme grew revenue 40% in 2023.", ["Revenue grew 40 percent in 2023."], "Acme")
    assert not numbers_fit("Acme has 50 clients.", ["We have about 50 clients."], "Acme")  # the page hedges
    # but not a count the page gives to something else
    assert not numbers_fit("Gymshark has over 10 million customers.",
                           ["We are over 10 million strong, with customers in over 200 countries."], "Gymshark")


if __name__ == "__main__":
    tests = [f for n, f in sorted(globals().items()) if n.startswith("test_")]
    for t in tests:
        t()
    print(f"{len(tests)} passed")
