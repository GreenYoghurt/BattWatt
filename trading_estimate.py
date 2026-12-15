"""'Handelen': an estimate of what battery-trading services yield, from the
figures they (and others) publish. NOT a simulation.

Trading services (Zonneplan, Frank Energie, Tibber, ...) steer a home battery
across several markets at once (day-ahead, intraday, imbalance / aFRR / FCR)
and settle the proceeds on the energy bill. We can't simulate those markets
(no imbalance or reserve prices, no view on their algorithms or fees), so this
module turns their published results into a yearly € per kWh battery capacity
range and applies it to the user's battery. See docs/optimization-and-control.md.

No Streamlit here: app.py and report.py both use it.
"""
from dataclasses import dataclass

# Published figures, normalised to € per kWh battery capacity per year,
# mostly incl. VAT. Collected December 2026; marketing claims are marked.
# kind: "gemeten" (measured / reported average), "claim" (marketing estimate).
PUBLISHED_FIGURES = [
    {
        "service": "Zonneplan (Nexus, Powerplay)",
        "figure": "gem. €300 / €475 / €606 in 6 maanden voor 10 / 15 / 20 kWh (pagina mei 2026)",
        "eur_per_kwh_year": "60–63",
        "kind": "gemiddelde van de aanbieder",
        "url": "https://www.zonneplan.nl/thuisbatterij/opbrengst",
    },
    {
        "service": "Frank Energie (Slim Handelen)",
        "figure": "praktijkresultaten 2025 per batterijmodel (Bliq, Sessy); €1.298/jaar geschat voor 20 kWh",
        "eur_per_kwh_year": "22–53 (praktijk), 65 (schatting)",
        "kind": "gemiddelde van de aanbieder / claim",
        "url": "https://www.frankenergie.nl/nl/thuisbatterij/vergelijken",
    },
    {
        "service": "Tibber (Homevolt, Grid Rewards)",
        "figure": "~€1.020 prijsoptimalisatie + ~€550 Grid Rewards per jaar voor 15–20 kWh (aug. 2026)",
        "eur_per_kwh_year": "79–105",
        "kind": "claim",
        "url": "https://solarmagazine.nl/nieuws-zonne-energie/i44608/",
    },
    {
        "service": "Eneco + Sessy (proef)",
        "figure": "gem. €195 per jaar uitgekeerd, ~100 huishoudens, 5 kWh",
        "eur_per_kwh_year": "39",
        "kind": "gemeten",
        "url": "https://solarmagazine.nl/nieuws-zonne-energie/i43577/",
    },
    {
        "service": "Vereniging Eigen Huis (jaartest, feb. 2026)",
        "figure": "tot €900 per jaar met 20 kWh",
        "eur_per_kwh_year": "≤45",
        "kind": "gemeten (beste geval)",
        "url": "https://radar.avrotros.nl/artikel/hoeveel-levert-een-thuisbatterij-nu-echt-op-62333",
    },
]

# When PUBLISHED_FIGURES were last checked against their sources (shown in the UI).
FIGURES_CHECKED_ON = "15 december 2026"

# Why there is no automatic update. Checked December 2026: Frank Energie's and
# Tibber's APIs only return battery results after logging in, Zonneplan has no
# API, and the crowd-sourced overview mijnbatterij.nl has undocumented
# endpoints whose robots.txt disallows automated access. So the figures above
# are maintained by hand, and the UI links to the live overviews instead.
NO_API_NOTE = (
    "Er is geen openbare API met actuele handelsresultaten: Frank Energie en Tibber tonen die alleen na "
    "inloggen, Zonneplan publiceert alleen een gemiddelde op de website, en mijnbatterij.nl staat geen "
    "geautomatiseerde toegang toe. De gebruikte cijfers zijn daarom met de hand verzameld (laatst "
    f"gecontroleerd op {FIGURES_CHECKED_ON}). Actuele cijfers bekijk je via de links."
)

# mijnbatterij.nl shows crowd-shared trading results per month from mid-2024.
MIJNBATTERIJ_MONTH_URL = "https://mijnbatterij.nl/resultaten/handel/maand/{month}"
MIJNBATTERIJ_FIRST_MONTH = "2024-06"
LIVE_OVERVIEWS = [
    ("mijnbatterij.nl: handelsresultaten per maand (gedeeld door gebruikers, per aanbieder)",
     "https://mijnbatterij.nl/resultaten/handel/maand"),
    ("mijnbatterij.nl: jaaroverzicht", "https://mijnbatterij.nl/resultaten/handel/jaar"),
    ("Zonneplan: gemiddelde opbrengst per batterijgrootte", "https://www.zonneplan.nl/thuisbatterij/opbrengst"),
    ("Frank Energie: resultaten per batterijmodel", "https://www.frankenergie.nl/nl/thuisbatterij/vergelijken"),
]

# Range used for the estimate, € per kWh capacity per year (incl. VAT), for
# 2025–2026 market conditions. Central = where the measured averages of
# Zonneplan and Frank cluster; high = good years / high-power batteries (not
# Tibber's claim); low = power-limited batteries, partial control.
LOW_EUR_PER_KWH_YEAR = 25.0
CENTRAL_EUR_PER_KWH_YEAR = 50.0
HIGH_EUR_PER_KWH_YEAR = 75.0

# Published results come from batteries of roughly 0.25–0.5 C (kW per kWh).
# Below this, power rather than capacity limits trading: scale down linearly.
REFERENCE_C_RATE = 0.25

DAYS_PER_YEAR = 365.0


@dataclass
class TradingEstimate:
    capacity_kwh: float
    power_factor: float         # 1.0, or < 1 for a power-limited battery
    low_year: float             # € per year
    central_year: float
    high_year: float
    period_fraction: float      # share of a year covered by the meter data
    low: float                  # € for the data period (as the bill)
    central: float
    high: float

    def as_dict(self):
        return dict(self.__dict__)


def power_factor(capacity_kwh, max_charge_kw, max_discharge_kw):
    """1.0 for a battery that can (dis)charge at >= REFERENCE_C_RATE, less
    for one whose power, not its capacity, limits how much it can trade."""
    if capacity_kwh <= 0:
        return 0.0
    c_rate = min(max_charge_kw, max_discharge_kw) / capacity_kwh
    return min(1.0, c_rate / REFERENCE_C_RATE)


def estimate_trading(battery, period_days=DAYS_PER_YEAR):
    """Low / central / high yearly trading benefit for a ``Battery``, and the
    same scaled to the meter-data period (the bill covers that period's
    flexible costs). Efficiency and standby are not used: published figures
    don't break results down by them."""
    capacity = float(battery.capacity_kwh)
    factor = power_factor(capacity, battery.max_charge_kw, battery.max_discharge_kw)
    year = [capacity * factor * rate for rate in
            (LOW_EUR_PER_KWH_YEAR, CENTRAL_EUR_PER_KWH_YEAR, HIGH_EUR_PER_KWH_YEAR)]
    fraction = max(0.0, float(period_days)) / DAYS_PER_YEAR
    return TradingEstimate(
        capacity_kwh=capacity, power_factor=factor,
        low_year=year[0], central_year=year[1], high_year=year[2],
        period_fraction=fraction,
        low=year[0] * fraction, central=year[1] * fraction, high=year[2] * fraction,
    )


def period_days(index):
    """Days covered by a DatetimeIndex of quarter-hours (count of intervals,
    so gaps don't count)."""
    if len(index) < 2:
        return 0.0
    step = (index[1] - index[0]).total_seconds() / 86400
    return len(index) * step


def period_months(start, end):
    """'YYYY-MM' of every calendar month between two timestamps (inclusive)."""
    import pandas as pd
    if start is None or end is None:
        return []
    months = pd.period_range(pd.Timestamp(start).to_period("M"), pd.Timestamp(end).to_period("M"), freq="M")
    return [str(m) for m in months]


def month_overview_links(start, end, max_links=24):
    """Links to mijnbatterij.nl's monthly trading results for the months the
    meter data covers, so users can compare the same period themselves.
    Months before mijnbatterij.nl has data are skipped."""
    months = [m for m in period_months(start, end) if m >= MIJNBATTERIJ_FIRST_MONTH]
    return [(m, MIJNBATTERIJ_MONTH_URL.format(month=m)) for m in months[-max_links:]]


def period_note(period_days_):
    """Dutch note on how the estimate relates to the data period."""
    note = (f"De schatting geldt voor precies dezelfde periode als de andere berekeningen: de {period_days_:.0f} "
            "dagen van je meetdata. Omdat er geen openbare maandcijfers zijn, is dat een **jaargemiddelde, "
            f"omgerekend naar die {period_days_:.0f} dagen**; seizoenen tellen dus niet mee.")
    if period_days_ < 330:
        note += (" Je meetdata beslaat minder dan een jaar, terwijl handelsopbrengsten per seizoen sterk verschillen "
                 "(zomer en najaar meestal hoger dan de winter). Vergelijk daarom ook de maandcijfers voor jouw "
                 "periode via de links.")
    return note


# ── Dutch explanation, shared by app.py and report.py ─────────────────────────

HOW_IT_WORKS = (
    "Bij **Handelen** laat je de batterij aansturen door een handelsdienst van een energieleverancier "
    "(bijvoorbeeld Zonneplan, Frank Energie of Tibber). Die zet de batterij in op meerdere markten tegelijk: "
    "de day-ahead markt, de intraday markt en de markten waarop netbeheerder TenneT het net in balans houdt "
    "(onbalans, aFRR, FCR). Soms komt daar een vergoeding voor het ontlasten van een vol stroomnet bij. "
    "De opbrengst wordt verrekend op je energierekening; de dienst houdt daarvan meestal een deel in. "
    "Je hebt er doorgaans een dynamisch contract van die leverancier voor nodig."
)

METHOD = (
    "**Dit is een schatting, geen simulatie.** De app kan die markten niet nabootsen: de prijzen van de "
    "balanceringsmarkten, de algoritmes en de afspraken van de diensten zijn niet openbaar. We gebruiken daarom "
    "wat de diensten en onafhankelijke testers over hun resultaten publiceren, omgerekend naar euro per kWh "
    "batterijcapaciteit per jaar (meestal incl. btw en na de vergoeding van de dienst, voor zover vermeld): "
    f"**laag €{LOW_EUR_PER_KWH_YEAR:.0f}, midden €{CENTRAL_EUR_PER_KWH_YEAR:.0f}, hoog "
    f"€{HIGH_EUR_PER_KWH_YEAR:.0f} per kWh per jaar** (marktomstandigheden 2025–2026). Een batterij met weinig "
    f"vermogen (minder dan {REFERENCE_C_RATE:.2f} kW per kWh) krijgt naar verhouding minder. Het bedrag wordt "
    "omgerekend naar de periode van je meetdata en afgetrokken van je kosten zonder batterij. We tellen er geen "
    "eigen besparing op zonnestroom bij op, omdat de gepubliceerde cijfers die vaak al bevatten."
)

DIFFERENCES = (
    "**Verschil met de andere strategieën:** *PV Prioriteit* en *Kosten Optimaal (MPC)* zijn echte simulaties "
    "met jouw verbruik, je zonnestroom en de day-ahead prijzen per kwartier. PV Prioriteit gebruikt alleen eigen "
    "zonnestroom; MPC handelt ook met het net, maar alleen op de day-ahead markt en met een perfecte voorspelling. "
    "Handelen gebruikt je meetdata alleen voor de kosten zonder batterij; het voordeel van de batterij komt uit "
    "gepubliceerde cijfers en hangt dus niet af van jouw verbruik of zonnepanelen."
)

UNCERTAINTY = (
    "**Onzekerheid:** de cijfers komen grotendeels van de aanbieders zelf, over verschillende perioden, en zijn "
    "niet onafhankelijk gecontroleerd. De opbrengst daalt sinds 2024 doordat steeds meer batterijen meedoen en de "
    "balanceringsmarkten veranderen; na het einde van de salderingsregeling in 2027 verwachten onderzoekers "
    "(o.a. CE Delft) een flinke verdere daling. De opbrengst is ook sterk seizoensgebonden. Resultaten uit het "
    "verleden bieden geen garantie."
)
