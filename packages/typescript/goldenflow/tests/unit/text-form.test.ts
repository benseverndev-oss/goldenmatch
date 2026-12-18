/**
 * The text form a string op reads for a non-string cell, matching Python
 * goldenflow (`_text_form` / `_text_series`, tests/engine/test_text_form.py).
 *
 * A number reads as `String(v)`: a whole number is its integer string, the form
 * Python now gives a whole float (`1995.0` -> "1995"), so a float year column is
 * a year on both sides. A `Date` reads as `dateText`: "YYYY-MM-DD HH:MM:SS" in
 * UTC, a fraction only when non-zero, as Python's `str(datetime)`. It used to be
 * `String(date)` (local time, "Tue Jan 02 2024 ... GMT-0500 (...)"), which
 * depended on the machine's time zone and which no date transform parsed.
 */
import { describe, expect, it } from "vitest";
import { dateText } from "../../src/core/data.js";
import { TransformEngine } from "../../src/index.js";

const run = (values: unknown[], op: string): unknown[] =>
  new TransformEngine({ transforms: [{ column: "c", ops: [op] }] })
    .transformDf(values.map((c) => ({ c })))
    .rows.map((r) => r["c"]);

const utc = (...a: [number, number, number, number?, number?, number?, number?]) =>
  new Date(Date.UTC(a[0], a[1], a[2], a[3] ?? 0, a[4] ?? 0, a[5] ?? 0, a[6] ?? 0));

describe("dateText", () => {
  it("matches Python str(datetime)", () => {
    expect(dateText(utc(2024, 0, 2, 3, 4, 5))).toBe("2024-01-02 03:04:05");
    expect(dateText(utc(2024, 0, 2))).toBe("2024-01-02 00:00:00");
    expect(dateText(utc(1999, 11, 31, 23, 59, 59, 123))).toBe("1999-12-31 23:59:59.123000");
    expect(dateText(new Date("x"))).toBe("Invalid Date");
  });
});

describe("non-string cells under string ops", () => {
  // Same answers as Python's PINNED cases for the values both sides share.
  it("a whole-number year is a year", () => {
    expect(run([1995.0, 2001.5, null, 0, -3, 12345], "date_iso8601").map(String)).toEqual(
      ["1995-01-01", "2001.5", "null", "0", "-3", "12345"],
    );
  });

  it("a Date is parsed by the date transforms, whatever the local time zone", () => {
    const dates = [utc(2024, 0, 2, 3, 4, 5), utc(2024, 0, 2), utc(2000, 1, 29, 12)];
    expect(run(dates, "date_iso8601")).toEqual(["2024-01-02", "2024-01-02", "2000-02-29"]);
    expect(run(dates, "strip")).toEqual([
      "2024-01-02 03:04:05",
      "2024-01-02 00:00:00",
      "2000-02-29 12:00:00",
    ]);
    // A fraction stays, and the core does not parse it (as in Python).
    expect(run([utc(1999, 11, 31, 23, 59, 59, 123)], "date_iso8601")).toEqual([
      "1999-12-31 23:59:59.123000",
    ]);
  });
});
