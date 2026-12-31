// A pen resting on the glass is making contact, not hovering: `buttons` is the tell.
export const isHoveringPointer = (event: {
  pointerType: string;
  buttons: number;
}) => event.pointerType !== "touch" && event.buttons === 0;
