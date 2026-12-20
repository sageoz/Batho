module Data.Queue ( Stack(..), module Stack, enqueue ) where

enqueue :: a -> [a] -> [a]
enqueue x xs = xs ++ [x]
