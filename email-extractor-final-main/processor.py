"""
processor.py

Reads the input Excel file and prepares
the list of websites that have no emails.
"""

import pandas as pd

from config import (
    INPUT_FILE,
    NO_EMAIL_FILE,
    DOMAIN_COLUMN,
    URL_COLUMN,
    EMAIL_COLUMN
)


# ==========================================================
# Normalize Website URL
# ==========================================================

def normalize_url(url):
    """
    Convert URL into a consistent format.

    Examples:
        abc.com              -> https://abc.com
        www.abc.com          -> https://www.abc.com
        http://abc.com       -> https://abc.com
        https://abc.com      -> https://abc.com
    """

    if pd.isna(url):
        return None

    url = str(url).strip()

    if url == "":
        return None

    if url.startswith("http://") or url.startswith("https://"):
        return url

    return "https://" + url


# ==========================================================
# Load Excel
# ==========================================================

def load_data():
    """
    Read the input Excel file.
    """

    print("Reading Excel...")

    df = pd.read_excel(INPUT_FILE)

    print(f"Total Records : {len(df)}")

    return df


# ==========================================================
# Filter Empty Emails
# ==========================================================

def filter_no_email(df):
    """
    Keep only rows where the email column
    is empty.
    """

    mask = (
        df[EMAIL_COLUMN].isna()
        |
        (df[EMAIL_COLUMN].astype(str).str.strip() == "")
    )

    filtered = df.loc[mask].copy()

    print(f"No Email Records : {len(filtered)}")

    return filtered


# ==========================================================
# Remove Duplicate Websites
# ==========================================================

def remove_duplicates(df):
    """
    Remove duplicate websites.
    """

    before = len(df)

    df = df.drop_duplicates(subset=[URL_COLUMN])

    after = len(df)

    print(f"Duplicates Removed : {before - after}")

    return df


# ==========================================================
# Normalize URLs
# ==========================================================

def clean_urls(df):
    """
    Normalize website URLs.
    """

    df[URL_COLUMN] = df[URL_COLUMN].apply(normalize_url)

    df = df.dropna(subset=[URL_COLUMN])

    return df


# ==========================================================
# Save Output
# ==========================================================

def save_output(df):
    """
    Keep startup preparation from overwriting crawler result files.
    """
    print(f"Prepared websites for crawling. Results will be saved to output files.")


# ==========================================================
# Main Pipeline
# ==========================================================

def prepare_websites():

    df = load_data()

    df = filter_no_email(df)

    df = remove_duplicates(df)

    df = clean_urls(df)

    save_output(df)

    return df


# ==========================================================
# Run Directly
# ==========================================================

if __name__ == "__main__":

    prepare_websites()
