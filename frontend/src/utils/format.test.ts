import { describe, expect, it } from "vitest";
import {
  cleanBuyerName,
  daysLeft,
  daysUntil,
  deadlineStatus,
  formatDateTime,
} from "./format";

describe("cleanBuyerName", () => {
  it("drops a trailing bracket that only repeats the name", () => {
    expect(cleanBuyerName("HEC (HEC)")).toBe("HEC");
    expect(cleanBuyerName("Pakistan Railways (PAKISTAN RAILWAYS)")).toBe(
      "Pakistan Railways",
    );
    expect(
      cleanBuyerName(
        "National Bank of Pakistan (NBP) (National Bank of Pakistan (NBP))",
      ),
    ).toBe("National Bank of Pakistan (NBP)");
  });

  it("keeps a useful acronym bracket and collapses spaces", () => {
    expect(cleanBuyerName("  Pakistan  Institute of Medical Sciences (PIMS) ")).toBe(
      "Pakistan Institute of Medical Sciences (PIMS)",
    );
  });

  it("renders missing names as an em dash", () => {
    expect(cleanBuyerName(null)).toBe("—");
    expect(cleanBuyerName("   ")).toBe("—");
  });
});

describe("formatDateTime", () => {
  it("renders null, undefined and blank values as an em dash", () => {
    expect(formatDateTime(null)).toBe("—");
    expect(formatDateTime(undefined)).toBe("—");
    expect(formatDateTime("   ")).toBe("—");
  });

  it("shows the stored wall time, dropping the ISO separator and offset", () => {
    expect(formatDateTime("2026-10-21T11:00:00+05:00")).toBe(
      "2026-10-21 11:00:00",
    );
    // Python str(datetime) uses a space instead of "T"; both occur.
    expect(formatDateTime("2026-10-21 11:00:00+05:00")).toBe(
      "2026-10-21 11:00:00",
    );
    expect(formatDateTime("2026-10-21T06:00:00Z")).toBe(
      "2026-10-21 06:00:00",
    );
  });

  it("returns unparseable values untouched instead of guessing", () => {
    expect(formatDateTime("not a date")).toBe("not a date");
  });
});

describe("deadlineStatus", () => {
  const now = new Date("2026-10-06T12:00:00Z");

  it("is muted for missing or unparseable deadlines", () => {
    expect(deadlineStatus(null, now)).toEqual({
      label: "Deadline not specified",
      tone: "muted",
    });
    expect(deadlineStatus("whenever", now).tone).toBe("muted");
  });

  it("is danger once the deadline has passed", () => {
    expect(deadlineStatus("2026-10-05T11:00:00Z", now)).toEqual({
      label: "Closed",
      tone: "danger",
    });
  });

  it("is warn within a week, counting partial days up", () => {
    // 2026-10-06T12:00Z -> 2026-10-09T11:00Z is 2d23h; ceil gives 3.
    expect(deadlineStatus("2026-10-09T11:00:00Z", now)).toEqual({
      label: "3 days left",
      tone: "warn",
    });
  });

  it("is ok beyond a week", () => {
    // 44d23h away; ceil gives 45.
    expect(deadlineStatus("2026-11-20T11:00:00Z", now)).toEqual({
      label: "45 days left",
      tone: "ok",
    });
  });
});

describe("daysUntil", () => {
  const now = new Date("2026-10-06T12:00:00Z");

  it("uses the same day count as the badge, rounded up", () => {
    // 2d23h away: both surfaces must say 3, not 3 vs 2.
    expect(daysUntil("2026-10-09T11:00:00Z", now)).toBe(3);
    expect(daysUntil("2026-11-20T11:00:00Z", now)).toBe(45);
  });

  it("is null for missing, blank or unparseable dates", () => {
    expect(daysUntil(null, now)).toBeNull();
    expect(daysUntil(undefined, now)).toBeNull();
    expect(daysUntil("   ", now)).toBeNull();
    expect(daysUntil("whenever", now)).toBeNull();
  });

  it("counts a deadline later today as one day left", () => {
    expect(daysUntil("2026-10-06T13:00:00Z", now)).toBe(1);
  });

  it("never goes negative once the deadline has passed", () => {
    expect(daysUntil("2026-10-05T11:00:00Z", now)).toBe(0);
  });
});

describe("daysLeft", () => {
  const now = new Date("2026-10-06T12:00:00Z");

  it("rounds a partial day up so 1.4 days away is 2", () => {
    // 1 day 9.6 hours: ceil -> 2. Math.floor would have said 1.
    expect(daysLeft("2026-10-07T21:36:00Z", now)).toBe(2);
  });

  it("is null for unusable input and 0 for a passed deadline", () => {
    expect(daysLeft(null, now)).toBeNull();
    expect(daysLeft("whenever", now)).toBeNull();
    expect(daysLeft("2026-10-06T12:00:00Z", now)).toBe(0);
  });
});

describe("one deadline rule", () => {
  // 1.4 days after the fixed "now": the case that used to disagree.
  const now = new Date("2026-10-06T12:00:00Z");
  const inOnePointFourDays = "2026-10-07T21:36:00Z";

  it("gives the badge and the countdown the same day count", () => {
    const badge = deadlineStatus(inOnePointFourDays, now);
    const countdown = daysUntil(inOnePointFourDays, now);
    expect(badge.label).toBe("2 days left");
    expect(countdown).toBe(2);
    expect(badge.label).toContain(`${countdown} days`);
  });

  it("agrees for every deadline in a sweep of partial days", () => {
    for (let hours = 1; hours <= 24 * 10; hours += 5) {
      const deadline = new Date(
        now.getTime() + hours * 60 * 60 * 1000,
      ).toISOString();
      const badge = deadlineStatus(deadline, now);
      const countdown = daysUntil(deadline, now);
      const expected = Math.ceil(hours / 24);
      expect(countdown).toBe(expected);
      expect(badge.label).toBe(
        `${expected} day${expected === 1 ? "" : "s"} left`,
      );
    }
  });
});
