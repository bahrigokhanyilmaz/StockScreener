"""
EDGAR Monthly Maintenance Lambda
==================================
Monthly scheduled Lambda that discovers alternative XBRL tags for companies with missing metrics.
Foreign filers are no longer a monthly reference file: Step 1 builds them daily from their own filings.

Triggered by: EventBridge monthly rule (1st of each month, 6 AM UTC)
"""

import sys
import os

sys.path.insert(0, os.path.dirname(__file__))

from discover_edgar_tags import handler as discovery_handler


def handler(event, context):
    """Lambda entry point — runs the monthly tag discovery."""
    print("=== Monthly EDGAR Maintenance ===")

    # An error propagates, so the Lambda reports a failure (and the CloudWatch alarm fires)
    # instead of returning success with an error inside.
    discovery_result = discovery_handler(event, context)
    return {
        "tag_discovery": discovery_result,
    }
