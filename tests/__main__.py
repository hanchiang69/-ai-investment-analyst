"""繁體中文的離線測試摘要。"""

import logging
import sys
import unittest
import warnings
from pathlib import Path

logging.disable(logging.CRITICAL)
warnings.filterwarnings("ignore", category=DeprecationWarning, module="exchange_calendars.*")
suite = unittest.defaultTestLoader.discover(str(Path(__file__).parent))
result = unittest.TestResult()
suite.run(result)
print(
    f"離線模擬測試共 {result.testsRun} 項，失敗 {len(result.failures)} 項，錯誤 {len(result.errors)} 項。"
)
for case, _ in result.failures + result.errors:
    print(f"未通過　{case.id()}")
sys.exit(0 if result.wasSuccessful() and result.testsRun else 1)
