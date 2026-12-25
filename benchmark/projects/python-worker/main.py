from datetime import datetime

from dateutil.relativedelta import relativedelta

start = datetime(2026, 1, 31)
print("next reports:", [(start + relativedelta(months=n)).date().isoformat() for n in range(1, 4)])
