"""Build the saudi_retail.duckdb sample database.

A fictional Saudi retail chain ("Nakheel Market") with stores across the
Kingdom, a bilingual (Arabic / English) product catalogue, loyalty customers,
and one calendar year (2025) of sales lines priced in SAR with 15% VAT.

The data is synthetic and deterministic (fixed random seed), so every run
produces the same database and the NL→SQL examples in knowledge/sql/ return
the same answers.

Usage:
    python seed/build_db.py                 # writes ./data/saudi_retail.duckdb
    python seed/build_db.py --out /tmp/db   # writes /tmp/db/saudi_retail.duckdb
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import random
import tempfile
from pathlib import Path

import duckdb

SEED = 2030  # Vision 2030
YEAR = 2025
VAT_RATE = 0.15

# (store_id, name_en, name_ar, city_en, city_ar, region_en, region_ar, format, opened)
STORES = [
    (
        1,
        "Olaya",
        "العليا",
        "Riyadh",
        "الرياض",
        "Riyadh",
        "منطقة الرياض",
        "hypermarket",
        "2016-03-01",
    ),
    (
        2,
        "Al Malqa",
        "الملقا",
        "Riyadh",
        "الرياض",
        "Riyadh",
        "منطقة الرياض",
        "supermarket",
        "2019-09-15",
    ),
    (
        3,
        "Al Naseem",
        "النسيم",
        "Riyadh",
        "الرياض",
        "Riyadh",
        "منطقة الرياض",
        "express",
        "2022-01-10",
    ),
    (
        4,
        "Tahlia",
        "التحلية",
        "Jeddah",
        "جدة",
        "Makkah",
        "منطقة مكة المكرمة",
        "hypermarket",
        "2017-05-20",
    ),
    (
        5,
        "Al Rawdah",
        "الروضة",
        "Jeddah",
        "جدة",
        "Makkah",
        "منطقة مكة المكرمة",
        "supermarket",
        "2020-02-01",
    ),
    (
        6,
        "Al Aziziyah",
        "العزيزية",
        "Makkah",
        "مكة المكرمة",
        "Makkah",
        "منطقة مكة المكرمة",
        "supermarket",
        "2018-07-07",
    ),
    (
        7,
        "Quba",
        "قباء",
        "Madinah",
        "المدينة المنورة",
        "Madinah",
        "منطقة المدينة المنورة",
        "supermarket",
        "2019-04-12",
    ),
    (
        8,
        "Al Faisaliyah",
        "الفيصلية",
        "Dammam",
        "الدمام",
        "Eastern",
        "المنطقة الشرقية",
        "hypermarket",
        "2018-01-15",
    ),
    (
        9,
        "Corniche",
        "الكورنيش",
        "Al Khobar",
        "الخبر",
        "Eastern",
        "المنطقة الشرقية",
        "express",
        "2023-03-03",
    ),
    (
        10,
        "Al Mansak",
        "المنسك",
        "Abha",
        "أبها",
        "Asir",
        "منطقة عسير",
        "supermarket",
        "2021-06-01",
    ),
    (
        11,
        "Al Rayyan",
        "الريان",
        "Buraydah",
        "بريدة",
        "Qassim",
        "منطقة القصيم",
        "supermarket",
        "2021-10-10",
    ),
    (
        12,
        "Al Muruj",
        "المروج",
        "Tabuk",
        "تبوك",
        "Tabuk",
        "منطقة تبوك",
        "express",
        "2024-02-22",
    ),
]

# (product_id, name_en, name_ar, category_en, category_ar, unit_price_sar excl. VAT)
PRODUCTS = [
    (1, "Sukkari dates 1kg", "تمر سكري ١ كجم", "Dates", "تمور", 38.00),
    (2, "Ajwa dates 500g", "تمر عجوة ٥٠٠ جم", "Dates", "تمور", 65.00),
    (3, "Khalas dates 1kg", "تمر خلاص ١ كجم", "Dates", "تمور", 30.00),
    (4, "Saudi coffee 500g", "قهوة سعودية ٥٠٠ جم", "Coffee & Tea", "قهوة وشاي", 42.00),
    (5, "Cardamom 250g", "هيل ٢٥٠ جم", "Coffee & Tea", "قهوة وشاي", 55.00),
    (6, "Red tea 100 bags", "شاي أحمر ١٠٠ كيس", "Coffee & Tea", "قهوة وشاي", 18.50),
    (7, "Basmati rice 5kg", "أرز بسمتي ٥ كجم", "Pantry", "مواد غذائية", 48.00),
    (8, "Vermicelli 400g", "شعيرية ٤٠٠ جم", "Pantry", "مواد غذائية", 6.50),
    (9, "Laban 2L", "لبن ٢ لتر", "Dairy", "ألبان", 9.75),
    (10, "Fresh milk 2L", "حليب طازج ٢ لتر", "Dairy", "ألبان", 11.00),
    (11, "Labneh 500g", "لبنة ٥٠٠ جم", "Dairy", "ألبان", 13.50),
    (12, "Whole chicken 1kg", "دجاج كامل ١ كجم", "Fresh Meat", "لحوم طازجة", 21.00),
    (13, "Naimi lamb 1kg", "لحم نعيمي ١ كجم", "Fresh Meat", "لحوم طازجة", 89.00),
    (14, "Arabic bread 6pcs", "خبز عربي ٦ حبات", "Bakery", "مخبوزات", 2.75),
    (15, "Samosa pastry pack", "رقائق سمبوسة", "Bakery", "مخبوزات", 8.00),
    (16, "Vimto 710ml", "فيمتو ٧١٠ مل", "Beverages", "مشروبات", 12.50),
    (17, "Water 12x600ml", "مياه ١٢×٦٠٠ مل", "Beverages", "مشروبات", 10.00),
    (18, "Oud incense 50g", "بخور عود ٥٠ جم", "Home & Gifts", "منزل وهدايا", 120.00),
    (19, "Eid gift box", "علبة هدايا العيد", "Home & Gifts", "منزل وهدايا", 150.00),
    (20, "Laundry detergent 3L", "منظف غسيل ٣ لتر", "Household", "منظفات", 34.00),
]

# Store format → relative traffic.
FORMAT_WEIGHT = {"hypermarket": 3.0, "supermarket": 1.8, "express": 1.0}

CHANNELS = [("in_store", 0.78), ("online", 0.22)]
PAYMENTS = [
    ("mada", 0.52),
    ("apple_pay", 0.18),
    ("visa_mastercard", 0.14),
    ("cash", 0.10),
    ("bnpl", 0.06),
]
TIERS = [("none", 0.45), ("silver", 0.35), ("gold", 0.15), ("platinum", 0.05)]

# Season windows in 2025 (Gregorian). Approximate; see knowledge/caveats/.
RAMADAN = (dt.date(2025, 3, 1), dt.date(2025, 3, 29))
EID_AL_FITR = (dt.date(2025, 3, 30), dt.date(2025, 4, 2))
EID_AL_ADHA = (dt.date(2025, 6, 6), dt.date(2025, 6, 9))
FOUNDING_DAY = dt.date(2025, 2, 22)
NATIONAL_DAY = dt.date(2025, 9, 23)
WHITE_FRIDAY = (dt.date(2025, 11, 21), dt.date(2025, 11, 30))

SEASON_BOOST = {  # category → multiplier during the season
    "ramadan": {
        "Dates": 3.0,
        "Beverages": 2.2,
        "Bakery": 2.0,
        "Dairy": 1.6,
        "Pantry": 1.5,
    },
    "eid": {"Home & Gifts": 4.0, "Fresh Meat": 1.8, "Dates": 1.5, "Coffee & Tea": 1.6},
    "adha": {"Fresh Meat": 4.0, "Coffee & Tea": 1.4},
}


def pick(rng: random.Random, weighted: list[tuple[str, float]]) -> str:
    return rng.choices([v for v, _ in weighted], weights=[w for _, w in weighted])[0]


def season_of(d: dt.date) -> str | None:
    if RAMADAN[0] <= d <= RAMADAN[1]:
        return "ramadan"
    if EID_AL_FITR[0] <= d <= EID_AL_FITR[1]:
        return "eid"
    if EID_AL_ADHA[0] <= d <= EID_AL_ADHA[1]:
        return "adha"
    return None


def day_traffic(d: dt.date) -> float:
    t = 1.0
    if d.weekday() in (3, 4):  # Thu evening / Fri: busiest shopping days
        t *= 1.35
    if d.weekday() == 5:  # Sat (weekend)
        t *= 1.15
    if d.day >= 25 or d.day <= 2:  # salaries land around the 27th
        t *= 1.25
    s = season_of(d)
    if s == "ramadan":
        t *= 1.4
    elif s in ("eid", "adha"):
        t *= 1.6
    if d in (FOUNDING_DAY, NATIONAL_DAY):
        t *= 1.8
    if WHITE_FRIDAY[0] <= d <= WHITE_FRIDAY[1]:
        t *= 1.7
    return t


def build(out_dir: Path) -> Path:
    rng = random.Random(SEED)
    out_dir.mkdir(parents=True, exist_ok=True)
    db_path = out_dir / "saudi_retail.duckdb"
    if db_path.exists():
        db_path.unlink()

    customers = []
    for cid in range(1, 1201):
        home = rng.choices(STORES, weights=[FORMAT_WEIGHT[s[7]] for s in STORES])[0]
        joined = dt.date(2019, 1, 1) + dt.timedelta(days=rng.randint(0, 6 * 365))
        customers.append((cid, pick(rng, TIERS), home[0], joined, rng.random() < 0.7))

    lines = []
    sale_id = 0
    line_id = 0
    day = dt.date(YEAR, 1, 1)
    while day.year == YEAR:
        for store in STORES:
            opened = dt.date.fromisoformat(store[8])
            if opened > day:
                continue
            n_baskets = int(
                rng.gauss(14, 3) * FORMAT_WEIGHT[store[7]] * day_traffic(day)
            )
            for _ in range(max(n_baskets, 0)):
                sale_id += 1
                channel = pick(rng, CHANNELS) if store[7] != "express" else "in_store"
                payment = pick(rng, PAYMENTS)
                if channel == "online" and payment == "cash":
                    payment = "mada"
                member = rng.random() < 0.6
                cust = rng.choice(customers)[0] if member else None
                season = season_of(day)
                weights = [
                    SEASON_BOOST.get(season or "", {}).get(p[3], 1.0) for p in PRODUCTS
                ]
                for product in rng.choices(
                    PRODUCTS, weights=weights, k=rng.randint(1, 5)
                ):
                    line_id += 1
                    qty = rng.choices([1, 2, 3, 4], weights=[60, 25, 10, 5])[0]
                    gross = round(product[5] * qty, 2)
                    discount = (
                        round(gross * 0.20, 2)
                        if (
                            WHITE_FRIDAY[0] <= day <= WHITE_FRIDAY[1]
                            and rng.random() < 0.6
                        )
                        else 0.0
                    )
                    net = round(gross - discount, 2)
                    vat = round(net * VAT_RATE, 2)
                    lines.append(
                        (
                            line_id,
                            sale_id,
                            day,
                            store[0],
                            cust,
                            product[0],
                            qty,
                            gross,
                            discount,
                            net,
                            vat,
                            round(net + vat, 2),
                            channel,
                            payment,
                        )
                    )
        day += dt.timedelta(days=1)

    con = duckdb.connect(str(db_path))
    con.execute("""
        CREATE TABLE stores (
            store_id INTEGER PRIMARY KEY, store_name_en VARCHAR, store_name_ar VARCHAR,
            city_en VARCHAR, city_ar VARCHAR, region_en VARCHAR, region_ar VARCHAR,
            store_format VARCHAR, opened_on DATE)
    """)
    con.executemany("INSERT INTO stores VALUES (?,?,?,?,?,?,?,?,?)", STORES)
    con.execute("""
        CREATE TABLE products (
            product_id INTEGER PRIMARY KEY, product_name_en VARCHAR, product_name_ar VARCHAR,
            category_en VARCHAR, category_ar VARCHAR, unit_price_sar DECIMAL(10,2))
    """)
    con.executemany("INSERT INTO products VALUES (?,?,?,?,?,?)", PRODUCTS)
    con.execute("""
        CREATE TABLE customers (
            customer_id INTEGER PRIMARY KEY, loyalty_tier VARCHAR, home_store_id INTEGER,
            joined_on DATE, marketing_opt_in BOOLEAN)
    """)
    con.executemany("INSERT INTO customers VALUES (?,?,?,?,?)", customers)
    con.execute("""
        CREATE TABLE sales_lines (
            line_id INTEGER PRIMARY KEY, sale_id INTEGER, sale_date DATE, store_id INTEGER,
            customer_id INTEGER, product_id INTEGER, quantity INTEGER,
            gross_sar DECIMAL(12,2), discount_sar DECIMAL(12,2), net_sar DECIMAL(12,2),
            vat_sar DECIMAL(12,2), total_sar DECIMAL(12,2), channel VARCHAR,
            payment_method VARCHAR)
    """)
    # Bulk-load the ~440k sales lines through a temporary CSV; row-by-row
    # executemany is far too slow at this volume.
    with tempfile.TemporaryDirectory() as tmp:
        csv_path = Path(tmp) / "sales_lines.csv"
        with csv_path.open("w", newline="") as fh:
            csv.writer(fh).writerows(
                (*row[:4], "" if row[4] is None else row[4], *row[5:]) for row in lines
            )
        con.execute(
            "INSERT INTO sales_lines SELECT * FROM read_csv(?, header=false, "
            "nullstr='', columns={'line_id':'INTEGER','sale_id':'INTEGER',"
            "'sale_date':'DATE','store_id':'INTEGER','customer_id':'INTEGER',"
            "'product_id':'INTEGER','quantity':'INTEGER','gross_sar':'DECIMAL(12,2)',"
            "'discount_sar':'DECIMAL(12,2)','net_sar':'DECIMAL(12,2)',"
            "'vat_sar':'DECIMAL(12,2)','total_sar':'DECIMAL(12,2)',"
            "'channel':'VARCHAR','payment_method':'VARCHAR'})",
            [str(csv_path)],
        )
    con.close()
    return db_path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--out", type=Path, default=Path(__file__).resolve().parent.parent / "data"
    )
    args = parser.parse_args()
    path = build(args.out)
    con = duckdb.connect(str(path), read_only=True)
    for table in ("stores", "products", "customers", "sales_lines"):
        n = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        print(f"{table:12s} {n:>8,d} rows")
    con.close()
    print(f"wrote {path}")


if __name__ == "__main__":
    main()
