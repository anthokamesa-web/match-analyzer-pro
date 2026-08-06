/**
 * Iter 118 — Country → flag mapping behaviour.
 */
import { flagForCountry, __test } from "../countryFlags";

describe("flagForCountry", () => {
  test("maps common European countries to their ISO emoji flags", () => {
    expect(flagForCountry("Spain")).toBe("🇪🇸");
    expect(flagForCountry("Germany")).toBe("🇩🇪");
    expect(flagForCountry("France")).toBe("🇫🇷");
    expect(flagForCountry("Italy")).toBe("🇮🇹");
    expect(flagForCountry("Portugal")).toBe("🇵🇹");
    expect(flagForCountry("Netherlands")).toBe("🇳🇱");
  });

  test("renders the special England 'subdivision' flag", () => {
    // The result is a multi-codepoint tag sequence — just assert it
    // starts with the black flag base codepoint U+1F3F4.
    const eng = flagForCountry("England");
    expect(eng.startsWith("\u{1F3F4}")).toBe(true);
  });

  test("renders Scotland + Wales subdivision flags", () => {
    expect(flagForCountry("Scotland").startsWith("\u{1F3F4}")).toBe(true);
    expect(flagForCountry("Wales").startsWith("\u{1F3F4}")).toBe(true);
  });

  test("returns globe emoji for international competitions", () => {
    expect(flagForCountry("World")).toBe("🌍");
    expect(flagForCountry("Europe")).toBe("🌍");
    expect(flagForCountry("International")).toBe("🌍");
  });

  test("returns empty string for unknown / null / blank input", () => {
    expect(flagForCountry(null)).toBe("");
    expect(flagForCountry(undefined)).toBe("");
    expect(flagForCountry("")).toBe("");
    expect(flagForCountry("   ")).toBe("");
    expect(flagForCountry("Atlantis")).toBe("");
  });

  test("trims whitespace from input", () => {
    expect(flagForCountry("  Spain  ")).toBe("🇪🇸");
  });

  test("handles aliases (USA → US, Türkiye → Turkey)", () => {
    expect(flagForCountry("USA")).toBe("🇺🇸");
    expect(flagForCountry("United States")).toBe("🇺🇸");
    expect(flagForCountry("Türkiye")).toBe("🇹🇷");
    expect(flagForCountry("Turkey")).toBe("🇹🇷");
    expect(flagForCountry("Czechia")).toBe("🇨🇿");
    expect(flagForCountry("Czech Republic")).toBe("🇨🇿");
  });

  test("private _iso2ToEmoji rejects malformed ISO codes", () => {
    expect(__test._iso2ToEmoji("ZZ").length).toBeGreaterThan(0); // valid range
    expect(__test._iso2ToEmoji("ab")).toBe(""); // lower-case rejected
    expect(__test._iso2ToEmoji("A")).toBe(""); // single char
    expect(__test._iso2ToEmoji(null)).toBe("");
  });
});
