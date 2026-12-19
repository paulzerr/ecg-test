#pragma once
#include "checked_board.h"

class MovesenseBoard : public CheckedBoard
{
public:
    explicit MovesenseBoard (BrainFlowInputParams params) : CheckedBoard (params) {}
};
