set -euo pipefail
git apply --whitespace=nowarn cph.patch
python3 -m pip install -q pytest
python3 -m pytest -q test_combo_columns.py
python3 build_site.py
git rm -q cph.patch apply_cost_per_hour.sh .github/workflows/apply_cost_per_hour.yml
git add README.md build_site.py site_template.html test_combo_columns.py docs
git config user.name "Buffy"
git config user.email "noreply@freebuff.com"
git commit -q -m "Add estimated hourly cost (Cost/hr) column to leaderboard tabs"
git push origin HEAD:main
