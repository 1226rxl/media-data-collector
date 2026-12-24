"""Create an example workbook locally. No network or account required."""
import csv
from pathlib import Path
from openpyxl import Workbook


def main():
    book = Workbook()
    with Path(__file__).with_name("events.csv").open(encoding="utf-8-sig") as source:
        for row in csv.reader(source):
            book.active.append(row)
    with Path("events.xlsx").open("xb") as target:
        book.save(target)


if __name__ == "__main__":
    main()
