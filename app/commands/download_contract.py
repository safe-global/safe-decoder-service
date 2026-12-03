# SPDX-License-Identifier: FSL-1.1-MIT
import typer
from hexbytes import HexBytes

from app.commands.styles import error, print_command_title, success
from app.datasources.db.database import transactional_session_context
from app.datasources.db.models import Contract
from app.services.contract_metadata_service import get_contract_metadata_service
from app.workers.tasks import broker_connection, get_contract_metadata_task


async def download_contract_command(address: str, chain_id: int):
    print_command_title(f"Downloading contract {address}")
    async with transactional_session_context():
        contract = await Contract.get_contract(HexBytes(address), chain_id)
    if contract:
        typer.echo(
            f"Contract: {address}, retries: {contract.fetch_retries}, contains ABI: {bool(contract.abi_id)}"
        )
    else:
        typer.echo(f"Contract {address} was never retrieved")

    contract_metadata_service = get_contract_metadata_service()
    contract_metadata = await contract_metadata_service.get_contract_metadata(
        contract_address=address, chain_id=chain_id
    )
    result = await contract_metadata_service.process_contract_metadata(
        contract_metadata
    )
    if result:
        success("Success download contract metadata")
        if (
            proxy_implementation_address
            := contract_metadata_service.get_proxy_implementation_address(
                contract_metadata
            )
        ):
            typer.echo("The contract is a proxy.")
            typer.echo(
                f"Adding task to download proxy implementation metadata with address {proxy_implementation_address}"
            )
            async with broker_connection():
                await get_contract_metadata_task.kiq(
                    address=proxy_implementation_address, chain_id=chain_id
                )
    else:
        error("Failed to download contract metadata")
