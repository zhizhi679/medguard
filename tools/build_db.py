import glob, sqlite3
import pandas as pd

conn = sqlite3.connect("db/drug.db")
cur = conn.cursor()
cur.executescript("""
DROP TABLE IF EXISTS ddi;
CREATE TABLE ddi (
  drug_a TEXT, drug_b TEXT, level TEXT,
  id_a TEXT, id_b TEXT,
  PRIMARY KEY (drug_a, drug_b)
);
CREATE INDEX idx_a ON ddi(drug_a);
CREATE INDEX idx_b ON ddi(drug_b);
""")

rows = []
for f in sorted(glob.glob("data/ddinter_downloads_code_*.csv")):
    df = pd.read_csv(f)
    print(f, df.shape, list(df.columns))
    for _, r in df.iterrows():
        a = str(r["Drug_A"]).strip().lower()
        b = str(r["Drug_B"]).strip().lower()
        if a > b:
            a, b = b, a
        rows.append((a, b, r["Level"], r["DDInterID_A"], r["DDInterID_B"]))

cur.executemany("INSERT OR IGNORE INTO ddi VALUES (?,?,?,?,?)", rows)
conn.commit()
n = cur.execute("select count(*) from ddi").fetchone()[0]
print("入库完成，相互作用条目：", n)