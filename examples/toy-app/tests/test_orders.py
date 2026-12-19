import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from orders import average_price, order_total


class TestOrders(unittest.TestCase):
    def test_order_total_applies_discount(self) -> None:
        self.assertEqual(order_total([10, 20], discount_percent=10), 27)

    def test_order_total_rejects_invalid_discount(self) -> None:
        with self.assertRaises(ValueError):
            order_total([10], discount_percent=101)

    def test_average_price(self) -> None:
        self.assertEqual(average_price([10, 20]), 15)


if __name__ == "__main__":
    unittest.main()
