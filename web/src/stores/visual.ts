import { create } from "zustand";
import { persist } from "zustand/middleware";
import { DEFAULT_GLASS_SETTINGS, type LiquidGlassSettings } from "../wave/Glass";
type Visual = { settings: LiquidGlassSettings; patch:(v:Partial<LiquidGlassSettings>)=>void; reset:()=>void };
export const useVisual=create<Visual>()(persist((set)=>({settings:{...DEFAULT_GLASS_SETTINGS},patch:(v)=>set(s=>({settings:{...s.settings,...v}})),reset:()=>set({settings:{...DEFAULT_GLASS_SETTINGS}})}),{name:"freedom-visual-preferences",partialize:s=>({settings:s.settings})}));
