
import sqlite3
import os
from werkzeug.security import generate_password_hash

DATABASE = os.path.join(os.path.dirname(__file__), "atm.db")


def hash_existing_pins():

    conn = sqlite3.connect(DATABASE)
    cursor = conn.cursor()

    users = cursor.execute(
        "SELECT account_no, pin FROM users"
    ).fetchall()

    updated_count = 0

    for account_no, pin in users:

        # Skip PINs that are already hashed
        if pin.startswith(("scrypt:", "pbkdf2:")):
            continue

        if len(pin) == 4 and pin.isdigit():

            hashed_pin = generate_password_hash(pin)

            cursor.execute("""
                UPDATE users
                SET pin = ?
                WHERE account_no = ?
            """, (hashed_pin, account_no))

            updated_count += 1

    conn.commit()
    conn.close()

    print(f"{updated_count} existing PINs hashed successfully.")


if __name__ == "__main__":
    hash_existing_pins()
