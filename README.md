# Company brief

[![ci](https://github.com/diegoharroyo/company-brief/actions/workflows/ci.yml/badge.svg)](https://github.com/diegoharroyo/company-brief/actions/workflows/ci.yml)

Give it a list of company websites and get back a short brief per company: what they sell, who they sell to, and
anything notable. **Every fact carries the exact sentence it comes from and the URL of that page**, and the code
checks it before keeping it. Facts that fail a check are dropped and logged with the reason, so a person can audit
both what was kept and what was thrown out.

Tested on 30 ecommerce and DTC brands, Indian and international (`companies.csv`: Mamaearth, boAt, Licious, Snitch,
Allbirds, Away, Gymshark…): 28 of 30 got a verified brief, 88 facts kept, 6 dropped with the reason logged,
US$ 0.019 for the whole run. The full output is in [`examples/`](examples).

## How a fact gets verified

The model is never asked to retype a quote, because that is where it paraphrases.

1. The homepage and the about page (found from the site's own links) are cleaned of menus, cookie banners,
   footers, promo strips and customer reviews, split into sentences and numbered: `H1, H2…` for the homepage,
   `A1, A2…` for the about page. Stat tiles ("1400+" on one line and "Customers" on the next) become one sentence;
   leftover menu entries ("Shirts", "Travel essentials") and product cards that open with a star rating are
   dropped.
2. The model writes each fact as a short sentence and cites the sentence numbers that support it.
3. Code, not the model, inserts the cited sentences word for word, each with its own URL, once each. The quotes
   always match the page. A cited sentence that shares no word with the fact (and has no number) is left out of
   its quotes, so a true fact isn't padded with unrelated lines.
4. A fact is kept only if:
   - it cites 1 to 10 sentences that exist, and at least one of them shares a word with it;
   - every number in it is in a cited sentence with the same value, the same unit and the same "over", "up to" or
     "about", next to a word that sits next to it in the fact. So "40%" is not backed by "40 stores", "$5M" is not backed by
     "€5M", "50,000 enterprises" is not backed by "500 enterprises and 50,000 users", and "founded in 2014" is not
     backed by "After graduating from MIT in 2014". "$5 million" does match "$5M", and "founded", "established", "started" and "began" count as one
     word next to a year;
   - at least 60% of its content words are in the cited sentences ("launched" matches "launch"; filler words,
     linking verbs like "sells", and the company's own name don't count);
   - every item of a list in it ("socks, underwear, and tees") has a word in the cited sentences, so one made-up
     item can't ride along with true ones;
   - it adds no negation, number word ("five", "a million"), superlative ("largest", "only"), code ("10x", "1st")
     or name that the cited sentences don't have, and drops no negation they do have. Word overlap alone would let
     "does not ship to the US" through on "ships to the US", and "tests on animals" through on "we never test on
     animals";
   - no earlier fact in the same section cites exactly the same sentences.

The thresholds are in `config.toml`. `tests/test_verify.py` has a case for each check.

A real drop from the run in `examples/`:

| Company | Model's claim | Why it was dropped |
|---|---|---|
| Plum | "Plum sells **skincare, hair care, and body wash** products." | It cites a product menu ("Cleanser", "Toner", "Serum", "Shampoo"…). "Skincare" and "body wash" aren't in it. |

An example brief (`examples/briefs.jsonl`, the first fact shortened to its first and last quote):

```json
{
  "company": "SUGAR Cosmetics",
  "website": "https://www.sugarcosmetics.com",
  "sells": [
    {
      "text": "SUGAR Cosmetics sells lipstick, makeup, and skincare.",
      "quotes": [
        {"text": "Meet SUGAR Glide Peptide Serum Lipstick, the serum-infused matte that gives you rich, saturated colour with feather-light comfort.", "url": "https://www.sugarcosmetics.com/"},
        {"text": "That's why, we carefully curate products from around the globe which meet every want and need there could possibly be when it comes to your makeup and skincare regime.", "url": "https://www.sugarcosmetics.com/pages/about-us"}
      ]
    }
  ],
  "sells_to": [
    {
      "text": "SUGAR Cosmetics sells to Indian women.",
      "quotes": [
        {"text": "We built SUGAR with one belief Indian women shouldn't have to settle.", "url": "https://www.sugarcosmetics.com/"},
        {"text": "We started SUGAR because Indian women deserved makeup that was made for them not borrowed from the West and adjusted later.", "url": "https://www.sugarcosmetics.com/"},
        {"text": "Every shade, every product we create is built to match real Indian skin tones and real Indian lives.", "url": "https://www.sugarcosmetics.com/"}
      ]
    }
  ],
  "notable": [
    {
      "text": "SUGAR Cosmetics offers the Glide Peptide Serum Lipstick.",
      "quotes": [
        {"text": "Meet SUGAR Glide Peptide Serum Lipstick, the serum-infused matte that gives you rich, saturated colour with feather-light comfort.", "url": "https://www.sugarcosmetics.com/"}
      ]
    }
  ]
}
```

## Results on 30 ecommerce brands

| | |
|---|---|
| Companies | 30 |
| With a verified brief | 28 |
| Failed | 2: Bewakoof answers 403 to plain HTTP and to the browser; Wakefit serves a "page not found" page to the browser |
| Facts kept / dropped | 88 / 6 |
| Why facts were dropped | too few of its words in the cited text 3 · a list item with none of its words in the cited text 2 · number not in the cited text 1 |
| Briefs with both what they sell and who to | 9 of 28. Most store homepages list products but never name the buyer, so `sells_to` stays empty there |
| Pages read | 52 (28 homepages, 24 about pages) |
| Pages that needed a browser | 8 of 52 |
| Cost | US$ 0.019 in total, about US$ 0.0006 per company (median ~1,300 tokens in, ~175 out) |
| Time | median 8 s per company, slowest 82 s (waiting out a rate limit); 94 s for all 30 at 4 at a time |

- **Facts kept / dropped:** a dropped claim never reaches the brief; it goes to `dropped.jsonl` with the reason and
  the sentences it cited.
- **Pages that needed a browser:** fetched with plain HTTP first; Playwright only when that gave too little text,
  an app shell, or an error.
- **Cost:** tokens at Google's list price for `gemini-3.1-flash-lite` (US$ 0.25 / 1.50 per million input/output
  tokens). The run itself used the free tier.

`examples/` holds `briefs.jsonl`, `dropped.jsonl` and `run.csv` (one row per company: which pages it read and how,
tokens, cost, seconds, and why anything was dropped or why the company failed).

## Run it

```sh
uv sync && uv run playwright install chromium
export GEMINI_API_KEY=...            # or OPENAI_API_KEY / ANTHROPIC_API_KEY, see below
uv run brief.py companies.csv        # csv with columns: name,website
```

Output goes to `out/`: `briefs.jsonl`, `dropped.jsonl`, `run.csv`, and a summary on screen.

**Choosing the model** is one block in `config.toml`:

| Provider | `provider` | `model` | `base_url` | `api_key_env` |
|---|---|---|---|---|
| Gemini (as tested) | `openai` | `gemini-3.1-flash-lite` | `https://generativelanguage.googleapis.com/v1beta/openai/` | `GEMINI_API_KEY` |
| OpenAI | `openai` | `gpt-4.1-mini` | `""` | `OPENAI_API_KEY` |
| Anthropic | `anthropic` | `claude-haiku-5-5` | ignored | `ANTHROPIC_API_KEY` |

`api_key_env` names the environment variable the key is read from; the run stops at once if it is empty. Any other
OpenAI-compatible API (a local model, a gateway) works through `base_url`. Update `price_per_mtok` so the cost log
stays right. The demo run used Gemini; the OpenAI and Anthropic paths use their official SDKs and the same checks.

**Your own output schema:** the `Fact` / `Brief` Pydantic models at the top of `brief.py` are the output; replace
`Brief` with yours and keep `quotes` on each fact.

## Robustness

- Concurrency limit, per-request timeouts, and retries with growing waits on page fetches and model calls (the model
  call waits longer, 10, 20 and 40 s, to ride out per-minute quotas). Only what can pass on a retry is retried:
  timeouts, dropped connections, 408, 429 and 5xx. Anything else, such as a bad API key or a missing page, is not
  retried.
- A company that still fails (a bot wall, a dead site, a "page not found" page) is skipped cleanly: status `failed`
  and the error in `run.csv`, and the rest of the run goes on.
- If the model's reply isn't valid JSON for the schema, it is asked once more.
- Temperature is 0 by default, so the same pages give the same brief from run to run.
- A CSV that can't be read, or a provider name that isn't `openai` or `anthropic`, stops the run before any request.

## Tests

`uv run python tests/test_verify.py` covers the checks, sentence splitting, stat tiles and finding the about page.
CI runs it on every push.

## Limits

- It reads two pages per company. Facts that only live deeper in the site (pricing, careers, case studies) won't
  show up.
- The checks lean strict, and some true facts get dropped: "grew to over 150 people" against "We've now grown to
  over 150 people" is dropped, because "grew" and "grown" don't match as words.
- Word overlap can't tell who a sentence is about: if the page says a product passed US$ 400M in revenue, a fact
  giving that number to the company passes. The quotes are attached so a reviewer sees that at a glance.
- Passing the checks means the cited sentences back the fact, not that it is the most useful fact on the page.
- It requests only those two pages per company (plus retries), with a browser-like user agent, and doesn't read
  `robots.txt`; check that fits the sites you run it on.
- Some sites block automated visitors even with a real browser; those show up as `failed` with the HTTP status.
- Stores that redirect by visitor country can answer with a regional page (`/en-ar/`); the brief is built from
  what that page says, and each quote carries the URL that was actually read.

MIT license.
