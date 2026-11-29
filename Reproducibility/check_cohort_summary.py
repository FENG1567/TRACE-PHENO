"""Verify cohort counts and ICU percentages from non-identifying aggregates."""
from pathlib import Path
import csv,json,math
def check(root=None):
    root=Path(root) if root else Path(__file__).resolve().parent/'aggregate_outputs'
    with (root/'MIMIC_COHORT_BURDEN.csv').open() as f:rows=list(csv.DictReader(f))
    for row in rows:
        n=int(row['admissions']);icu=int(row['icu_admissions']);deaths=int(row['deaths'])
        assert 0<=icu<=n and 0<=deaths<=n
        assert math.isclose(icu/n,float(row['icu_use']),abs_tol=1e-12)
        assert math.isclose(deaths/n,float(row['mortality']),abs_tol=1e-12)
    assert {r['phenotype'] for r in rows}=={'P0','P1','P2','P3'}
    return {'status':'PASS','cohorts':len(rows)}
if __name__=='__main__':print(json.dumps(check()))
