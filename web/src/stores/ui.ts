import { create } from "zustand";
export const useUI = create<{ fold: boolean; toggle: () => void }>((set) => ({
  fold: false,
  toggle: () => set((s) => ({ fold: !s.fold })),
}));
