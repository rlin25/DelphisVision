// @vitest-environment jsdom
// DV-068: the header's named slots and the workspace's narrow-screen layers (chat layer, drawer
// bottom sheet). Visual matching is in the PR screenshots; this pins the structure later issues fill.
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { Workspace } from "../panels/Workspace";
import { AppHeader, StatusBadge } from "./AppHeader";

afterEach(cleanup);

describe("AppHeader", () => {
  it("renders the wordmark and fills the named slots", () => {
    const { container } = render(
      <AppHeader
        status={<StatusBadge name="API" ok={false} label="unreachable" />}
        usageMeter={<span>meter</span>}
        health={<span>health</span>}
      />,
    );
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Delphi's Vision");
    const slot = (name: string) => container.querySelector(`[data-slot="${name}"]`);
    expect(slot("header-status")?.textContent).toContain("▲ unreachable");
    expect(slot("usage-meter")?.textContent).toBe("meter");
    expect(slot("health-panel")?.textContent).toBe("health");
    // With no replay control passed in, the slot holds a disabled stand-in.
    expect(screen.getByRole("button", { name: /Replay/ })).toHaveProperty("disabled", true);
  });

  it("leaves empty slots out", () => {
    const { container } = render(<AppHeader />);
    expect(container.querySelector('[data-slot="usage-meter"]')).toBeNull();
    expect(container.querySelector('[data-slot="health-panel"]')).toBeNull();
  });
});

describe("Workspace", () => {
  it("keeps every slot mounted and toggles the chat layer and the drawer sheet", () => {
    render(<Workspace chat={<p>chat</p>} graph={<p>graph</p>} drawer={<p>drawer</p>} timeline={<p>timeline</p>} />);
    for (const name of ["chat", "graph", "drawer", "timeline"]) expect(screen.getByText(name)).toBeTruthy();
    const ws = screen.getByTestId("workspace");
    fireEvent.click(screen.getByRole("button", { name: "Chat" }));
    expect(ws.dataset.chatOpen).toBe("true");
    fireEvent.click(screen.getByRole("button", { name: "Close chat" }));
    expect(ws.dataset.chatOpen).toBeUndefined();
    const sheet = screen.getByRole("button", { name: /Selected decision/ });
    fireEvent.click(sheet);
    expect(sheet.getAttribute("aria-expanded")).toBe("true");
    expect(ws.dataset.sheetOpen).toBe("true");
  });
});
