import time
import unittest


requires_clock_boottime = unittest.skipUnless(
    hasattr(time, 'CLOCK_BOOTTIME'),
    'requires time.CLOCK_BOOTTIME (Linux-only boot clock)',
)
