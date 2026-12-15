/**
 * Node surfaces (CLI, MCP, REST) enable the identity decision core themselves.
 *
 * The identity operations have no pure-TS copy of their rules: they ask
 * identity-core through identity-wasm. The lean `goldenmatch/core` entry leaves
 * enabling it to the caller (Workers can't compile wasm at runtime), but Node
 * always can, so a Node surface never makes its user do it. A backend the
 * caller already registered is left alone.
 */
import { enableIdentityWasm } from "../../core/identityWasm.js";
import { isIdentityWasmEnabled } from "../../core/identityWasmBackend.js";

export function ensureIdentityCore(): void {
  if (!isIdentityWasmEnabled()) enableIdentityWasm();
}
