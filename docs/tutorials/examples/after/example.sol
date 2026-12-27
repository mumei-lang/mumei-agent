// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

contract Example {
    function valueAt(uint256[] calldata values, uint256 index) external pure returns (uint256) {
        require(index < values.length);
        return values[index];
    }
}
