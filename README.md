# find-paper-PDF — Find and download academic papers by author

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![GitHub stars](https://img.shields.io/github/stars/Nightwalkie/find-paper-PDF?style=flat&logo=github)](https://github.com/Nightwalkie/find-paper-PDF/stargazers)
[![GitHub forks](https://img.shields.io/github/forks/Nightwalkie/find-paper-PDF?style=flat&logo=github)](https://github.com/Nightwalkie/find-paper-PDF/network/members)
[![Latest Release](https://img.shields.io/github/v/release/Nightwalkie/find-paper-PDF?logo=github)](https://github.com/Nightwalkie/find-paper-PDF/releases/latest)
[![Last Commit](https://img.shields.io/github/last-commit/Nightwalkie/find-paper-PDF?logo=github)](https://github.com/Nightwalkie/find-paper-PDF/commits/main)

Find academic papers by author name, institution, and date range via PubMed — then download the PDFs. Claude Code judges institution matches and flags field outliers, so you get only the papers that actually belong to your target author.

## What it does

1. **Search PubMed** by author name (auto-tries both Chinese Last-First and Western First-Last name orders), institution keywords, and date range
2. **Claude judges matches** — reads every paper's affiliations and decides whether this person really appears on each paper, handling typos, partial names, and dual affiliations
3. **Flags field outliers** — spots papers in a completely different research area (different person with same name)
4. **Downloads PDFs** via a bundled 7-source fallback engine (Unpaywall → Semantic Scholar → arXiv → PubMed Central → bioRxiv/medRxiv → publisher direct → Sci-Hub mirrors)
5. **Reports results** in a structured table with clickable DOI links for any failed downloads

## Prerequisites

- `python3` (3.8+, stdlib only — no `pip install` needed)
- (Recommended) An [Unpaywall contact email](https://unpaywall.org/products/api):

  ```bash
  export UNPAYWALL_EMAIL=you@example.com
  ```

Without it, Unpaywall is skipped and the remaining 6 sources still work.

## Installation

```bash
# Direct from GitHub
npx skills add Nightwalkie/find-paper-PDF -g
```

## Usage

In Claude Code, just type `/find-paper-PDF` and follow the prompts:

```
Author name? (First Name + Last Name)
Institution? (department, hospital, university, city)
Date from? (YYYY-MM-DD)
Date to? (YYYY-MM-DD)
```

The skill will search PubMed, Claude will judge which papers match, and PDFs will be downloaded to `output/papers/`.

## How it works

### Search (pubmed_search.py)

- Generates name-order variants (Chinese and Western) and searches all of them
- Fetches metadata and full affiliation text for every candidate PMID
- Deduplicates by DOI
- Outputs NDJSON with a `common_affiliations` summary to guide Claude's judgment

### Institution matching & field outlier detection (Claude)

Claude reads every paper's affiliations and uses language understanding to:

- Handle typos ("Nineth" → "Ninth")
- Handle partial names ("City Hospital" matches "City Hospital, University School of Medicine")
- Handle dual affiliations
- Reject clearly different people (same name + same hospital name but different department AND different city)
- Flag papers in a completely different research field

### PDF download (paper_fetch.py)

A bundled 7-source fallback engine that resolves DOIs to PDFs:

| Source | Coverage |
|--------|----------|
| Unpaywall | All disciplines |
| Semantic Scholar | All disciplines |
| arXiv | Physics, math, CS, statistics |
| PubMed Central | Biomedical |
| bioRxiv / medRxiv | Biology / medicine preprints |
| Publisher direct | Institutional access (opt-in) |
| Sci-Hub mirrors | All disciplines (last resort) |

## Known limitations

PDF download success varies by publisher:

| Publisher / Source | Reliability |
|--------------------|-------------|
| Europe PMC | **Reliable** — stable repository, no anti-bot challenges |
| Frontiers | **Reliable** — fully open access, direct PDF links |
| bioRxiv / medRxiv | Usually works — preprint API with direct download |
| arXiv | Usually works — direct PDF links |
| Unpaywall / Semantic Scholar | Varies — depends on whether an open-access copy exists |
| Elsevier, Springer, Nature, Wiley, other paywalled publishers | **Coin flip** — often blocked by paywalls, Cloudflare challenges, or anti-bot systems |

If a paper is behind a paywall with no open-access copy, the skill will report it as failed with a clickable DOI link so you can access it through your institution or browser.

## Environment variables

| Variable | Purpose |
|----------|---------|
| `UNPAYWALL_EMAIL` | Contact email for Unpaywall API (recommended) |
| `PAPER_FETCH_INSTITUTIONAL` | Set to `1` to enable publisher-direct fallback via institutional access |
| `PAPER_FETCH_NO_SCIHUB` | Set to `1` to disable Sci-Hub fallback |
| `PAPER_FETCH_SCIHUB_MIRRORS` | Comma-separated mirror hostnames to override defaults |

## License

[MIT](LICENSE)

This project includes `paper_fetch.py` from [Agents365-ai/paper-fetch](https://github.com/Agents365-ai/paper-fetch), used under the MIT License.

## Author

**Nightwalkie**

- GitHub: [https://github.com/Nightwalkie](https://github.com/Nightwalkie)
