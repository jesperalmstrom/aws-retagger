"""Core retagging functionality for AWS resources."""

import configparser
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Set

import boto3
import botocore.config
from botocore.exceptions import ClientError, NoCredentialsError, ProfileNotFound


@dataclass
class RetagPlan:
    """Plan for retagging operations on a set of resources."""

    arns: List[str]
    will_tag: Dict[str, str]
    will_untag: List[str]

    @property
    def resource_count(self) -> int:
        """Number of resources in this plan."""
        return len(self.arns)


class RetagRunner:
    """Main class for running AWS resource retagging operations."""

    def __init__(
        self,
        old_key: str,
        old_value: str,
        new_key: str,
        new_value: str,
        keep_old: bool = False,
        services: Optional[List[str]] = None,
        max_pages: int = 1000,
        sso_session: Optional[str] = None,
        logger: Optional[logging.Logger] = None,
    ):
        """Initialize the retag runner.

        Args:
            old_key: Existing tag key to match
            old_value: Existing tag value to match
            new_key: New tag key to apply
            new_value: New tag value to apply
            keep_old: Whether to keep the old tag after applying the new one
            services: List of resource type filters (e.g., ['ec2:instance', 's3:bucket'])
            max_pages: Maximum number of pages to process for safety
            sso_session: Filter profiles by specific SSO session name
            logger: Logger instance to use
        """
        self.old_key = old_key
        self.old_value = old_value
        self.new_key = new_key
        self.new_value = new_value
        self.keep_old = keep_old
        self.services = services or []
        self.max_pages = max_pages
        self.sso_session = sso_session
        self.logger = logger or logging.getLogger(__name__)

        # Configure boto3 with retries
        self.boto_config = botocore.config.Config(
            retries={"max_attempts": 10, "mode": "standard"}
        )

    def available_profiles(self) -> List[str]:
        """Get list of available AWS SSO profiles ending with -Admin.

        Returns:
            List of profile names that are SSO profiles ending with -Admin
        """
        try:
            # Get all available profiles
            session = boto3.Session()
            all_profiles = session.available_profiles
            
            # Filter for SSO profiles ending with -Admin
            sso_admin_profiles = []
            
            # Read AWS config file to check for SSO configuration
            config_path = Path.home() / ".aws" / "config"
            if config_path.exists():
                config = configparser.ConfigParser()
                config.read(config_path)
                
                for profile in all_profiles:
                    # Skip default profile section name handling
                    section_name = f"profile {profile}" if profile != "default" else "default"
                    
                    if section_name in config:
                        section = config[section_name]
                        # Check if it's an SSO profile and ends with -Admin
                        is_sso = section.get("sso_start_url") or section.get("sso_session")
                        
                        if is_sso and profile.endswith("-Admin"):
                            # If SSO session filter is specified, check it matches
                            if self.sso_session:
                                profile_sso_session = section.get("sso_session")
                                if profile_sso_session == self.sso_session:
                                    sso_admin_profiles.append(profile)
                                    self.logger.debug(f"Found SSO Admin profile for session '{self.sso_session}': {profile}")
                            else:
                                sso_admin_profiles.append(profile)
                                self.logger.debug(f"Found SSO Admin profile: {profile}")
            
            if not sso_admin_profiles:
                if self.sso_session:
                    self.logger.warning(f"No SSO profiles ending with '-Admin' found for session '{self.sso_session}'")
                else:
                    self.logger.warning("No SSO profiles ending with '-Admin' found")
                return []
            
            if self.sso_session:
                self.logger.info(f"Found {len(sso_admin_profiles)} SSO Admin profiles for session '{self.sso_session}'")
                self.logger.debug(f"Profiles: {sso_admin_profiles}")
            else:
                self.logger.info(f"Found {len(sso_admin_profiles)} SSO Admin profiles: {sso_admin_profiles}")
            return sso_admin_profiles
            
        except Exception as e:
            self.logger.warning(f"Could not list available profiles: {e}")
            return []

    def available_regions(self, session: boto3.Session) -> List[str]:
        """Get list of available regions for the given session.

        Args:
            session: Boto3 session

        Returns:
            List of region names
        """
        try:
            ec2 = session.client("ec2", config=self.boto_config)
            response = ec2.describe_regions()
            
            # Filter to only opted-in regions
            regions = []
            for region in response["Regions"]:
                opt_in_status = region.get("OptInStatus")
                if opt_in_status in [None, "opt-in-not-required", "opted-in"]:
                    regions.append(region["RegionName"])
            
            return sorted(regions)
        except Exception as e:
            self.logger.warning(f"Could not discover regions: {e}")
            return ["us-east-1"]  # Fallback to default region

    def find_resources(self, session: boto3.Session, region: str) -> List[str]:
        """Find resources matching the old tag key/value in a specific region.

        Args:
            session: Boto3 session
            region: AWS region name

        Returns:
            List of resource ARNs
        """
        try:
            client = session.client("resourcegroupstaggingapi", region_name=region, config=self.boto_config)
            
            tag_filters = [{"Key": self.old_key, "Values": [self.old_value]}]
            
            paginator = client.get_paginator("get_resources")
            page_iterator = paginator.paginate(
                TagFilters=tag_filters,
                ResourceTypeFilters=self.services,
                PaginationConfig={"MaxItems": self.max_pages * 50}  # Assume ~50 resources per page
            )

            arns = []
            pages_processed = 0
            
            for page in page_iterator:
                if pages_processed >= self.max_pages:
                    self.logger.warning(f"Reached max pages limit ({self.max_pages}) in {region}")
                    break
                
                for resource in page.get("ResourceTagMappingList", []):
                    arns.append(resource["ResourceARN"])
                
                pages_processed += 1

            self.logger.info(f"Found {len(arns)} resources in {region} (processed {pages_processed} pages)")
            return arns

        except ClientError as e:
            error_code = e.response["Error"]["Code"]
            if error_code == "UnauthorizedOperation":
                self.logger.warning(f"No permission to list resources in {region}")
            else:
                self.logger.error(f"Error finding resources in {region}: {e}")
            return []
        except Exception as e:
            self.logger.error(f"Unexpected error finding resources in {region}: {e}")
            return []

    def build_plan(self, arns: List[str]) -> RetagPlan:
        """Build a retagging plan for the given resource ARNs.

        Args:
            arns: List of resource ARNs

        Returns:
            RetagPlan with tagging operations
        """
        will_tag = {self.new_key: self.new_value}
        will_untag = []

        # Only untag if we're not keeping the old tag and the key is changing
        if not self.keep_old and self.old_key != self.new_key:
            will_untag.append(self.old_key)

        return RetagPlan(arns=arns, will_tag=will_tag, will_untag=will_untag)

    def apply_plan(
        self, session: boto3.Session, region: str, plan: RetagPlan, dry_run: bool = False
    ) -> Dict[str, int]:
        """Apply a retagging plan to resources.

        Args:
            session: Boto3 session
            region: AWS region name
            plan: RetagPlan to execute
            dry_run: If True, only log what would be done

        Returns:
            Dictionary with counts of operations performed
        """
        if not plan.arns:
            return {"tagged": 0, "untagged": 0, "errors": 0}

        if dry_run:
            self.logger.info(f"DRY RUN - Would tag {len(plan.arns)} resources in {region}")
            self.logger.info(f"DRY RUN - Would apply tags: {plan.will_tag}")
            if plan.will_untag:
                self.logger.info(f"DRY RUN - Would remove tags: {plan.will_untag}")
            return {"tagged": len(plan.arns), "untagged": len(plan.arns) if plan.will_untag else 0, "errors": 0}

        client = session.client("resourcegroupstaggingapi", region_name=region, config=self.boto_config)
        
        tagged_count = 0
        untagged_count = 0
        error_count = 0

        # Process in batches of 20 (API limit)
        batch_size = 20
        for i in range(0, len(plan.arns), batch_size):
            batch_arns = plan.arns[i:i + batch_size]
            
            try:
                # Apply new tags
                if plan.will_tag:
                    client.tag_resources(ResourceARNList=batch_arns, Tags=plan.will_tag)
                    tagged_count += len(batch_arns)
                    self.logger.debug(f"Tagged {len(batch_arns)} resources with {plan.will_tag}")

                # Remove old tags if needed
                if plan.will_untag:
                    client.untag_resources(ResourceARNList=batch_arns, TagKeys=plan.will_untag)
                    untagged_count += len(batch_arns)
                    self.logger.debug(f"Untagged {len(batch_arns)} resources, removed keys: {plan.will_untag}")

            except ClientError as e:
                error_code = e.response["Error"]["Code"]
                self.logger.error(f"Error processing batch in {region}: {error_code} - {e}")
                error_count += len(batch_arns)
            except Exception as e:
                self.logger.error(f"Unexpected error processing batch in {region}: {e}")
                error_count += len(batch_arns)

        return {"tagged": tagged_count, "untagged": untagged_count, "errors": error_count}

    def run_profile(self, profile: str, regions: List[str], dry_run: bool = False) -> Dict[str, int]:
        """Run retagging for a specific profile across given regions.

        Args:
            profile: AWS profile name
            regions: List of regions to process
            dry_run: If True, only log what would be done

        Returns:
            Dictionary with total counts across all regions
        """
        self.logger.info(f"Processing profile: {profile}")
        
        try:
            session = boto3.Session(profile_name=profile)
            # Test credentials
            sts = session.client("sts")
            identity = sts.get_caller_identity()
            self.logger.info(f"Using identity: {identity.get('Arn', 'Unknown')}")
        except (NoCredentialsError, ProfileNotFound) as e:
            self.logger.error(f"Could not create session for profile {profile}: {e}")
            return {"tagged": 0, "untagged": 0, "errors": 0, "regions_processed": 0}
        except Exception as e:
            self.logger.error(f"Error validating credentials for profile {profile}: {e}")
            return {"tagged": 0, "untagged": 0, "errors": 0, "regions_processed": 0}

        total_counts = {"tagged": 0, "untagged": 0, "errors": 0, "regions_processed": 0}

        for region in regions:
            self.logger.info(f"Processing region: {region}")
            
            try:
                # Find resources
                arns = self.find_resources(session, region)
                if not arns:
                    self.logger.info(f"No matching resources found in {region}")
                    continue

                # Build and apply plan
                plan = self.build_plan(arns)
                counts = self.apply_plan(session, region, plan, dry_run)
                
                # Update totals
                for key in ["tagged", "untagged", "errors"]:
                    total_counts[key] += counts[key]
                total_counts["regions_processed"] += 1

                self.logger.info(
                    f"Region {region} complete: {counts['tagged']} tagged, "
                    f"{counts['untagged']} untagged, {counts['errors']} errors"
                )

            except Exception as e:
                self.logger.error(f"Error processing region {region}: {e}")
                total_counts["errors"] += 1

        self.logger.info(
            f"Profile {profile} complete: {total_counts['tagged']} tagged, "
            f"{total_counts['untagged']} untagged, {total_counts['errors']} errors "
            f"across {total_counts['regions_processed']} regions"
        )

        return total_counts
