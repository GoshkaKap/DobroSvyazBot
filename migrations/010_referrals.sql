CREATE TABLE referral_codes (
    telegram_id INTEGER PRIMARY KEY REFERENCES users(telegram_id),
    code TEXT NOT NULL UNIQUE
);

CREATE TABLE referrals (
    invited INTEGER PRIMARY KEY REFERENCES users(telegram_id),
    inviter INTEGER NOT NULL REFERENCES referral_codes(telegram_id),
    CHECK (invited <> inviter)
);
CREATE INDEX referrals_by_inviter ON referrals(inviter);
CREATE INDEX participants_by_telegram_id ON participants(telegram_id);

CREATE TABLE referral_ledger (
    pair INTEGER NOT NULL,
    invited INTEGER NOT NULL,
    recipient INTEGER NOT NULL REFERENCES participants(id),
    delta INTEGER NOT NULL CHECK (delta BETWEEN 1 AND 5),
    happened INTEGER NOT NULL,
    PRIMARY KEY (pair, invited),
    FOREIGN KEY (pair, invited) REFERENCES assignments(pair, participant)
);
CREATE INDEX referral_ledger_by_recipient ON referral_ledger(recipient);
CREATE INDEX ledger_by_participant ON ledger(participant);

CREATE VIEW point_entries AS
SELECT participant, delta FROM ledger
UNION ALL
SELECT recipient, delta FROM referral_ledger;
