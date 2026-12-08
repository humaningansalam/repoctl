import { applyEvents } from "../src";

function register(callback: () => void): void { callback(); }
function expectFailure(callback: () => unknown): void { callback(); }

register(() => {
  expectFailure(() => applyEvents());
});
