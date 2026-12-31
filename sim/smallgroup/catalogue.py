"""
The need catalogue: 24 kinds of shared need a small business might have, in six families.

Everything here is made up for the simulation. No entry describes a real business in the pilot.
`cost` is a reference price in rupees for one shared purchase that meets the need for a group of about fifteen
businesses. `voice` is how an owner might put the need in their own words; the transcript writer in Study B is told
to paraphrase it, never to copy it. `min_frac` is the share of the reference price below which the purchase is of no
use (a half-paid cold room keeps nothing cold; half a training course is still some training).
"""
from __future__ import annotations

FAMILIES = ("logistics", "marketing", "paperwork", "equipment", "skills", "premises")

# id, family, title of the shared purchase, reference cost (rupees), minimum useful fraction, the need in an owner's words
NEEDS: list[tuple[str, str, str, int, float, str]] = [
    ("delivery",   "logistics", "Shared delivery rider for the lane",            72_000, 0.50, "orders go out late because nobody is free to deliver"),
    ("coldroom",   "logistics", "Shared cold storage unit",                     140_000, 0.90, "stock spoils because there is nowhere cold to keep it"),
    ("packaging",  "logistics", "One bulk packaging order",                      45_000, 0.40, "boxes and bags cost too much in small lots"),
    ("supplyrun",  "logistics", "Weekly shared supply run from the wholesale market", 54_000, 0.50, "a whole morning goes on fetching supplies"),
    ("photos",     "marketing", "Product photo days with a photographer",        36_000, 0.50, "the products look poor online because the photos are bad"),
    ("signage",    "marketing", "Lane signs and a shared map board",             40_000, 0.70, "visitors cannot find the shop from the main road"),
    ("social",     "marketing", "A part-time person to run social media pages",  66_000, 0.50, "no time to post online, so new customers never hear of us"),
    ("market",     "marketing", "Stall fees for a shared monthly market",        50_000, 0.40, "nowhere to meet new customers face to face"),
    ("accounts",   "paperwork", "A shared accountant for GST and filing",        78_000, 0.50, "tax filing eats days and the fines for mistakes are high"),
    ("licences",   "paperwork", "Help desk for licences and renewals",           42_000, 0.50, "licence renewals are confusing and take many visits"),
    ("legal",      "paperwork", "Standard contracts written by a lawyer",        30_000, 0.80, "suppliers and landlords change terms and nothing is in writing"),
    ("schemes",    "paperwork", "Help applying for government schemes",          38_000, 0.50, "there are subsidies we could get but the forms are too hard"),
    ("billing",    "equipment", "Shared billing and stock software",             60_000, 0.70, "bills are written by hand and stock is counted from memory"),
    ("power",      "equipment", "Battery backup for power cuts",                120_000, 0.85, "power cuts stop work and damage machines"),
    ("water",      "equipment", "Water filter and storage tank",                 64_000, 0.85, "clean water has to be bought in cans every day"),
    ("labels",     "equipment", "Shared label and barcode printer",              34_000, 0.90, "labels are handwritten and big shops refuse the products"),
    ("service",    "skills",    "Customer service and English training for staff", 48_000, 0.40, "staff struggle to talk with tourists and lose sales"),
    ("digital",    "skills",    "Workshops on selling online",                   36_000, 0.40, "we do not know how to list and sell on the big apps"),
    ("bookkeep",   "skills",    "A short bookkeeping course for owners",         28_000, 0.40, "we cannot tell which products make money"),
    ("hiring",     "skills",    "A shared pool of trained seasonal helpers",     88_000, 0.50, "in season there are not enough hands and new people take weeks to train"),
    ("waste",      "premises",  "Shared waste pickup and composting",            52_000, 0.60, "waste piles up and the pickup is irregular"),
    ("storage",    "premises",  "A shared rented store room",                    96_000, 0.80, "stock fills the shop floor because there is no store room"),
    ("lights",     "premises",  "Solar lights for the lane",                     70_000, 0.60, "the lane is dark in the evening and customers stay away"),
    ("security",   "premises",  "Shared cameras and a night watchman",          110_000, 0.60, "there have been thefts at night"),
]

K = len(NEEDS)
IDS = [n[0] for n in NEEDS]
FAMILY = [FAMILIES.index(n[1]) for n in NEEDS]
TITLE = [n[2] for n in NEEDS]
COST = [n[3] for n in NEEDS]
MIN_FRAC = [n[4] for n in NEEDS]
VOICE = [n[5] for n in NEEDS]

# Trades for made-up businesses (Study B gives each business a trade so the transcripts read like people).
TRADES = [
    "bakery", "tailoring shop", "spice and cashew seller", "pottery studio", "homestay", "cafe", "juice stall",
    "bicycle repair", "handloom shop", "soap and candle maker", "fish seller", "print shop", "flower seller",
    "yoga studio", "small farm shop", "tiffin service", "jewellery maker", "scooter rental", "bookshop",
    "pickle and preserves maker", "mobile repair", "salon", "nursery for plants", "catering kitchen",
]

assert K == 24 and len(set(IDS)) == K
