import styles from "./workspace.module.css";

/** Placeholder for the left column until the chat panel (DV-065) lands in this slot. */
export function ChatSlot() {
  return (
    <div className={styles.chatSlot} data-testid="chat-slot">
      <div className={styles.slotHeading}>Team chat (simulated)</div>
      <p className={styles.slotNote}>The chat panel arrives here.</p>
    </div>
  );
}
