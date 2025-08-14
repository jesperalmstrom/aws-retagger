"""Command-line interface for AWS resource retagging."""

import argparse
import logging
import sys
from typing import List, Optional

from .core import RetagRunner


def parse_args() -> argparse.Namespace:
    """Parse command-line arguments.

    Returns:
        Parsed arguments namespace
    """
    parser = argparse.ArgumentParser(
        description="Retag AWS resources across profiles and regions using Resource Groups Tagging API",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Dry run across all local profiles, auto-discover regions
  retagger -ok Owner -ov Legacy -nk Owner -nv Platform -d

  # Specific profiles & regions
  retagger -ok CostCenter -ov 1234 -nk CostCenter -nv 5678 -p dev,prod -r eu-west-1,eu-north-1

  # Filter by resource types
  retagger -ok Environment -ov Test -nk Environment -nv Prod -s ec2:instance,s3:bucket -d

  # Keep old tag while adding new one
  retagger -ok Team -ov OldTeam -nk Team -nv NewTeam -ko
        """,
    )

    # Required arguments
    parser.add_argument(
        "-ok", "--old-key",
        required=True,
        help="Existing tag key to match"
    )
    parser.add_argument(
        "-ov", "--old-value",
        required=True,
        help="Existing tag value to match"
    )
    parser.add_argument(
        "-nk", "--new-key",
        required=True,
        help="New tag key to apply"
    )
    parser.add_argument(
        "-nv", "--new-value",
        required=True,
        help="New tag value to apply"
    )

    # Optional arguments
    parser.add_argument(
        "-ko", "--keep-old",
        action="store_true",
        help="Keep the old tag after applying the new one"
    )
    parser.add_argument(
        "-r", "--regions",
        help="Comma-separated regions (default: discover per profile)"
    )
    parser.add_argument(
        "-p", "--profiles",
        help="Comma-separated profiles (default: SSO profiles ending with -Admin)"
    )
    parser.add_argument(
        "--sso-session",
        help="Filter profiles by specific SSO session name (optional)"
    )
    parser.add_argument(
        "-s", "--services",
        help="Comma-separated ResourceTypeFilters (e.g., ec2:instance,s3:bucket)"
    )
    parser.add_argument(
        "-d", "--dry-run",
        action="store_true",
        help="Plan only; don't call tagging APIs"
    )
    parser.add_argument(
        "-m", "--max-pages",
        type=int,
        default=1000,
        help="Safety cap for pagination (default: 1000)"
    )
    parser.add_argument(
        "-l", "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default="INFO",
        help="Logging level (default: INFO)"
    )

    return parser.parse_args()


def setup_logger(level: str) -> logging.Logger:
    """Set up logging configuration.

    Args:
        level: Logging level string

    Returns:
        Configured logger instance
    """
    logger = logging.getLogger("retagger")
    logger.setLevel(getattr(logging, level))

    # Remove existing handlers to avoid duplicates
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)

    # Create console handler with formatting
    handler = logging.StreamHandler()
    formatter = logging.Formatter(
        "%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    )
    handler.setFormatter(formatter)
    logger.addHandler(handler)

    return logger


def parse_comma_separated(value: Optional[str]) -> List[str]:
    """Parse comma-separated string into list.

    Args:
        value: Comma-separated string or None

    Returns:
        List of strings, empty if input is None
    """
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def main() -> int:
    """Main entry point for the CLI.

    Returns:
        Exit code (0 for success, 1 for error)
    """
    args = parse_args()
    logger = setup_logger(args.log_level)

    # Parse comma-separated arguments
    profiles = parse_comma_separated(args.profiles)
    regions = parse_comma_separated(args.regions)
    services = parse_comma_separated(args.services)

    # Create runner
    runner = RetagRunner(
        old_key=args.old_key,
        old_value=args.old_value,
        new_key=args.new_key,
        new_value=args.new_value,
        keep_old=args.keep_old,
        services=services,
        max_pages=args.max_pages,
        sso_session=getattr(args, 'sso_session', None),
        logger=logger,
    )

    logger.info("Starting AWS resource retagging")
    logger.info(f"Old tag: {args.old_key}={args.old_value}")
    logger.info(f"New tag: {args.new_key}={args.new_value}")
    logger.info(f"Keep old tag: {args.keep_old}")
    logger.info(f"Dry run: {args.dry_run}")
    
    if services:
        logger.info(f"Resource type filters: {services}")
    
    try:
        # Determine profiles to process
        if not profiles:
            profiles = runner.available_profiles()
            logger.info(f"Auto-discovered profiles: {profiles}")
        else:
            logger.info(f"Using specified profiles: {profiles}")

        if not profiles:
            logger.error("No profiles available")
            return 1

        # Process each profile
        total_counts = {"tagged": 0, "untagged": 0, "errors": 0, "regions_processed": 0}
        
        for profile in profiles:
            # Determine regions for this profile
            profile_regions = regions
            if not profile_regions:
                try:
                    import boto3
                    session = boto3.Session(profile_name=profile)
                    profile_regions = runner.available_regions(session)
                    logger.info(f"Auto-discovered regions for {profile}: {profile_regions}")
                except Exception as e:
                    logger.warning(f"Could not discover regions for {profile}: {e}")
                    profile_regions = ["us-east-1"]  # Fallback
            else:
                logger.info(f"Using specified regions for {profile}: {profile_regions}")

            # Run retagging for this profile
            counts = runner.run_profile(profile, profile_regions, args.dry_run)
            
            # Update totals
            for key in ["tagged", "untagged", "errors", "regions_processed"]:
                total_counts[key] += counts[key]

        # Final summary
        logger.info("=" * 60)
        logger.info("FINAL SUMMARY")
        logger.info(f"Total resources tagged: {total_counts['tagged']}")
        logger.info(f"Total resources untagged: {total_counts['untagged']}")
        logger.info(f"Total errors: {total_counts['errors']}")
        logger.info(f"Total regions processed: {total_counts['regions_processed']}")
        logger.info(f"Profiles processed: {len(profiles)}")

        if args.dry_run:
            logger.info("This was a DRY RUN - no actual changes were made")

        # Return appropriate exit code
        if total_counts["errors"] > 0:
            logger.warning("Completed with errors")
            return 1
        else:
            logger.info("Completed successfully")
            return 0

    except KeyboardInterrupt:
        logger.info("Operation cancelled by user")
        return 1
    except Exception as e:
        logger.error(f"Unexpected error: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
