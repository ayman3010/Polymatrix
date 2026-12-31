// Letters for an avatar without a picture: the first letter of the Polymarket pseudonym,
// else of the display name, else the first two hex characters of the wallet.
export function avatarInitials({ pseudonym, name, wallet }: { pseudonym?: string | null; name?: string | null; wallet?: string | null }) {
  const text = (pseudonym || name || "").trim();
  if (text && !text.startsWith("0x")) return text[0].toUpperCase();
  const hex = (wallet || "").replace(/^0x/i, "");
  return hex ? hex.slice(0, 2).toUpperCase() : "?";
}
