export type Rights = {
  plan: "free" | "premium";
  premium_active: boolean;
  premium_until: string | null;
  server_time: string;
  available: Record<string, boolean>;
  features: Record<string, boolean>;
  consent: boolean;
  wave_mode: string | null;
  admin?: boolean;
};
export type User = {
  id: number;
  name: string;
  avatar: string;
  status: string;
  rights: Rights;
  csrf: string;
};
export type Library = {
  likes: { id: number; artist: string; title: string }[];
  playlists: { id: number; title: string }[];
};
export type Eq = {
  enabled: boolean;
  gains: number[];
  presets: Record<string, number[]>;
};
