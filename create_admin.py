
import sqlite3
import os
from getpass import getpass
from werkzeug.security import generate_password_hash

DATABASE = os.path.join(os.path.dirname(__file__), "atm.db")


def create_admin():

    username = input("Enter Admin Username: ").strip()
    password = getpass("Enter Admin Password: ")

    if not username or not password:
        print("Username and password are required.")
        return

    conn = sqlite3.connect(DATABASE)
    cursor = conn.cursor()

    cursor.execute(
        "SELECT id FROM admin WHERE username = ?",
        (username,)
    )

    if cursor.fetchone():
        print("Admin already exists.")
    else:
        hashed_password = generate_password_hash(password)

        cursor.execute("""
            INSERT INTO admin (username, password)
            VALUES (?, ?)
        """, (username, hashed_password))

        conn.commit()
        print("Admin created successfully!")

    conn.close()


if __name__ == "__main__":
    create_admin()
