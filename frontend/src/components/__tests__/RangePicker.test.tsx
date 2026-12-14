import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { RangePicker } from "../RangePicker";
import { I18nProvider } from "../../lib/i18n";

/**
 * Custom range inputs: typing a date fires "" and partial years before the
 * value is complete. Those must neither crash the render ("Invalid time
 * value") nor move the range.
 */
function setup() {
  const onChange = vi.fn();
  const value = { from: 1_765_000_000, to: 1_765_086_400 };
  const { container } = render(
    <I18nProvider initialLocale="de">
      <RangePicker value={value} onChange={onChange} live={false} onLiveChange={vi.fn()} />
    </I18nProvider>,
  );
  fireEvent.click(screen.getByRole("button", { name: /custom|benutzer/i }));
  const inputs = container.querySelectorAll<HTMLInputElement>('input[type="datetime-local"]');
  expect(inputs).toHaveLength(2);
  return { onChange, value, from: inputs[0]!, to: inputs[1]! };
}

describe("RangePicker custom inputs", () => {
  it("ignores an empty (incomplete) value instead of throwing", () => {
    const { onChange, from } = setup();
    expect(() => fireEvent.change(from, { target: { value: "" } })).not.toThrow();
    expect(onChange).not.toHaveBeenCalled();
  });

  it("ignores partial years while typing", () => {
    const { onChange, to } = setup();
    for (const v of ["0002-08-13T13:34", "0020-08-13T13:34", "0202-08-13T13:34"]) {
      fireEvent.change(to, { target: { value: v } });
    }
    expect(onChange).not.toHaveBeenCalled();
  });

  it("applies a complete value", () => {
    const { onChange, value, from } = setup();
    fireEvent.change(from, { target: { value: "2026-08-13T13:34" } });
    expect(onChange).toHaveBeenCalledWith({ ...value, from: Math.floor(new Date("2026-08-13T13:34").getTime() / 1000) });
  });
});
